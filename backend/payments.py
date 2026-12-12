"""Server-side simulated billing and payment endpoints."""

import hmac
import json
import os
import re
import sqlite3
import time
from threading import Lock

from flask import Blueprint, current_app, jsonify, render_template, request
from itsdangerous import BadSignature, TimestampSigner

from . import auth, database


QUOTE_MAX_AGE = 120
LOOKUPS_PER_MINUTE = 30
LATEST_PAYMENT_ORDER = "ORDER BY paid_at DESC, id DESC LIMIT 1"
SESSION_WITH_PAYMENT = f"""
    SELECT s.id, s.user_id, s.license_plate, s.entry_time, s.exit_time, s.status, spot.spot_number,
           payment.id AS payment_id, payment.paid_at, payment.valid_until,
           CASE WHEN s.status = 'completed' THEN COALESCE((
               SELECT SUM(amount) FROM payments WHERE session_id = s.id
           ), 0) END AS total_paid_bani
    FROM parking_sessions AS s
    JOIN parking_spots AS spot ON spot.id = s.spot_id
    LEFT JOIN payments AS payment ON payment.id = (
        SELECT id FROM payments WHERE session_id = s.id {LATEST_PAYMENT_ORDER}
    )
"""


def _positive_setting(name, default):
    value = os.environ.get(name, str(default)).strip()
    if re.fullmatch(r"[0-9]{1,10}", value) and 0 < int(value) <= 2**31 - 1:
        return int(value)
    raise ValueError(f"{name} must be an integer from 1 to 2147483647.")


def settings():
    return {
        "TARIFF_BANI_PER_HOUR": _positive_setting("SMART_PARKING_TARIFF_BANI_PER_HOUR", 500),
        "EXIT_GRACE_SECONDS": _positive_setting("SMART_PARKING_EXIT_GRACE_SECONDS", 900),
    }


def calculate_charge(elapsed_seconds, tariff_bani_per_hour):
    started_minutes = (max(0, elapsed_seconds) + 59) // 60
    return (started_minutes * tariff_bani_per_hour + 59) // 60


def latest_payment(connection, session_id):
    return connection.execute(
        f"SELECT id, paid_at, valid_until FROM payments WHERE session_id = ? {LATEST_PAYMENT_ORDER}",
        (session_id,),
    ).fetchone()


def payment_is_valid(row, now):
    return row is not None and row["paid_at"] is not None and row["paid_at"] <= now < row["valid_until"]


def payment_state(row, now, tariff_bani_per_hour):
    """Derive payment validity without releasing the parking allocation."""
    paid_at = row["paid_at"]
    if row["status"] == "completed":
        return "completed", 0
    if paid_at is None:
        return "unpaid", calculate_charge(now - row["entry_time"], tariff_bani_per_hour)
    if payment_is_valid(row, now):
        return "paid_valid", 0
    return "additional_due", calculate_charge(now - paid_at, tariff_bani_per_hour)


def _fingerprint(row, purpose, *values):
    # Hash the binding so a public reference or quote contains no database IDs.
    payload = json.dumps([
        "parking-payment-v1", purpose, auth.csrf_token(), row["id"], row["license_plate"],
        row["entry_time"], *values,
    ]).encode("utf-8")
    key = current_app.secret_key
    if isinstance(key, str):
        key = key.encode("utf-8")
    return hmac.digest(key, payload, "sha256").hex().encode("ascii")


def _quote_fingerprint(row, amount, purpose):
    return _fingerprint(row, purpose, row["payment_id"], amount)


def _quote_signer():
    return TimestampSigner(current_app.secret_key, salt="smart-parking-payment")


def _valid_quote(token, row, amount, purpose):
    if not token.isascii() or len(token) > 256:
        return False
    try:
        fingerprint = _quote_signer().unsign(token, max_age=QUOTE_MAX_AGE)
    except BadSignature:
        return False
    return hmac.compare_digest(fingerprint, _quote_fingerprint(row, amount, purpose))


def _summary(row, now, purpose):
    state, amount = payment_state(row, now, current_app.config["TARIFF_BANI_PER_HOUR"])
    end = row["exit_time"] if state == "completed" else now
    summary = {
        "license_plate": row["license_plate"],
        "elapsed_seconds": max(0, end - row["entry_time"]),
        "amount_due_bani": amount,
        "payment_state": state,
        "grace_seconds_remaining": row["valid_until"] - now if state == "paid_valid" else 0,
        "quote": _quote_signer().sign(_quote_fingerprint(row, amount, purpose)).decode("ascii") if amount else None,
    }
    if purpose == "public":
        summary["session_reference"] = _fingerprint(row, "lookup").decode("ascii")
    return summary


def account_sessions(connection, user_id, now):
    rows = connection.execute(
        SESSION_WITH_PAYMENT + " WHERE s.user_id = ? ORDER BY s.entry_time DESC, s.id DESC",
        (user_id,),
    )
    return [
        {**_summary(row, now, "account"), "id": row["id"], "spot_number": row["spot_number"],
         "entry_time": row["entry_time"], "exit_time": row["exit_time"],
         **({"total_paid_bani": row["total_paid_bani"]} if row["status"] == "completed" else {})}
        for row in rows
    ]


def _current_session(connection, *, plate=None, user_id=None, session_id=None):
    if plate is not None:
        condition, values = "s.license_plate = ?", (plate,)
    else:
        condition, values = "s.id = ? AND s.user_id = ?", (session_id, user_id)
    return connection.execute(
        SESSION_WITH_PAYMENT + f" WHERE s.status IN ('active', 'paid') AND {condition}",
        values,
    ).fetchone()


class PaymentConflict(ValueError):
    """A payment quote no longer matches an outstanding charge."""


def _pay(connection, quote, *, plate=None, user_id=None, session_id=None):
    purpose = "public" if plate is not None else "account"
    with database.write_transaction(connection):
        now = int(time.time())
        row = _current_session(connection, plate=plate, user_id=user_id, session_id=session_id)
        if row is None:
            if purpose == "public":
                raise PaymentConflict("The session is no longer available. Look up the plate again.")
            return None

        _, amount = payment_state(row, now, current_app.config["TARIFF_BANI_PER_HOUR"])
        if not amount or not _valid_quote(quote, row, amount, purpose):
            raise PaymentConflict("The payment quote changed or expired. Review the current amount before paying.")
        valid_until = now + current_app.config["EXIT_GRACE_SECONDS"]
        connection.execute(
            "INSERT INTO payments (session_id, amount, paid_at, valid_until) VALUES (?, ?, ?, ?)",
            (row["id"], amount, now, valid_until),
        )
        updated = connection.execute("UPDATE parking_sessions SET status = 'paid' WHERE id = ?", (row["id"],))
        if updated.rowcount != 1:
            raise sqlite3.IntegrityError("Payment did not update its parking session")
        # A paid session still owns its spot. Refresh only the payment projection.
        return _summary(_current_session(connection, plate=plate, user_id=user_id, session_id=session_id), now, purpose)


def create_blueprint(get_db):
    payments = Blueprint("payments", __name__)
    lookup_lock = Lock()
    lookup_counts = {}
    lookup_minute = None

    @payments.before_request
    def prepare():
        if not current_app.secret_key:
            return jsonify(error="Payments are temporarily unavailable."), 503
        if request.method == "POST" and not auth.valid_csrf_token():
            return jsonify(error="Invalid CSRF token. Reload the page and try again."), 400

    @payments.after_request
    def prevent_caching(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @payments.errorhandler(sqlite3.Error)
    def database_error(_error):
        current_app.logger.warning("Parking payment database operation failed")
        return jsonify(error="Payments are temporarily unavailable. Please try again."), 503

    @payments.errorhandler(PaymentConflict)
    def stale_quote(error):
        return jsonify(error=str(error)), 409

    @payments.get("/find-pay")
    def index():
        return render_template("find_pay.html", csrf_token=auth.csrf_token())

    @payments.post("/api/find-pay/lookup")
    def lookup():
        nonlocal lookup_minute
        address = request.remote_addr
        with lookup_lock:
            elapsed = int(time.monotonic())
            minute, second = divmod(elapsed, 60)
            if lookup_minute != minute:
                lookup_minute = minute
                lookup_counts.clear()
            used = lookup_counts.get(address, 0)
            if used >= LOOKUPS_PER_MINUTE:
                return jsonify(error="Too many lookups. Please wait and try again."), 429, {
                    "Retry-After": str(60 - second),
                }
            lookup_counts[address] = used + 1
        try:
            plate = database.normalize_license_plate(request.form.get("license_plate", ""))
        except ValueError as error:
            return jsonify(error=str(error)), 400
        row = _current_session(get_db(), plate=plate)
        reference = request.form.get("session_reference")
        if row is None or (
            reference is not None and (
                len(reference) != 64 or not reference.isascii()
                or not hmac.compare_digest(reference, _fingerprint(row, "lookup").decode("ascii"))
            )
        ):
            return jsonify(error="No current parking session for this plate."), 404
        return jsonify(_summary(row, int(time.time()), "public"))

    @payments.post("/api/find-pay/pay")
    def pay_by_plate():
        try:
            plate = database.normalize_license_plate(request.form.get("license_plate", ""))
        except ValueError as error:
            return jsonify(error=str(error)), 400
        return jsonify(_pay(get_db(writable=True), request.form.get("quote", ""), plate=plate))

    @payments.post("/api/parking/sessions/<int:session_id>/pay")
    def pay_from_account(session_id):
        user = auth.current_user(get_db)
        if user is None:
            return jsonify(error="Please sign in to pay for your parking session."), 401
        if session_id > 2**63 - 1:
            return jsonify(error="Parking session not found."), 404
        result = _pay(get_db(writable=True), request.form.get("quote", ""), user_id=user["id"], session_id=session_id)
        if result is None:
            return jsonify(error="Parking session not found."), 404
        return jsonify(result)

    return payments
