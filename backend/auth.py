"""Account forms and signed-cookie authentication."""

import re
import secrets
import sqlite3
from functools import lru_cache
from time import time

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash


SESSION_SECONDS = 8 * 60 * 60
USERNAME_PATTERN = re.compile(r"[A-Za-z0-9_]{3,32}")
EMAIL_LOCAL_PATTERN = re.compile(r"[A-Za-z0-9_+%-]+(?:\.[A-Za-z0-9_+%-]+)*")
DOMAIN_LABEL_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def _normalize_email(value):
    email = value.strip()
    local, separator, domain = email.partition("@")
    labels = domain.split(".")
    if (
        not separator or len(email) > 254 or len(local) > 64
        or not EMAIL_LOCAL_PATTERN.fullmatch(local)
        or len(labels) < 2
        or not all(DOMAIN_LABEL_PATTERN.fullmatch(label) for label in labels)
    ):
        return None
    return email.lower()


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def _valid_csrf_token():
    submitted = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    # compare_digest accepts only ASCII strings.
    return (
        len(submitted) == 43 and submitted.isascii()
        and isinstance(expected, str) and expected.isascii()
        and secrets.compare_digest(submitted, expected)
    )


def current_user(get_db):
    user_id = session.get("user_id")
    if user_id is None:
        return None
    # Enforce the login deadline even if later form activity re-signs the cookie.
    if time() >= session.get("expires_at", 0):
        session.clear()
        return None
    user = get_db().execute(
        "SELECT id, username, email, role FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    if user is None:
        session.clear()
    return user


@lru_cache(maxsize=1)
def _dummy_password_hash():
    return generate_password_hash(secrets.token_urlsafe(32))


def create_blueprint(get_db):
    auth = Blueprint("auth", __name__)

    @auth.before_request
    def prepare_auth_request():
        if not current_app.secret_key:
            return _unavailable()
        if request.method == "POST":
            request.max_content_length = 8 * 1024
            if not _valid_csrf_token():
                return "Invalid CSRF token", 400

    @auth.after_request
    def prevent_caching(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @auth.errorhandler(sqlite3.Error)
    def handle_database_error(_error):
        current_app.logger.warning("Authentication database operation failed")
        return _unavailable()

    def _unavailable():
        if request.endpoint == "auth.me":
            return jsonify(error="authentication_unavailable"), 503
        return "Authentication is temporarily unavailable", 503

    @auth.route("/register", methods=("GET", "POST"))
    def register():
        if request.method != "POST":
            return _render_form("register.html")

        username = request.form.get("username", "").strip()
        email = _normalize_email(request.form.get("email", ""))
        password = request.form.get("password", "")
        if not USERNAME_PATTERN.fullmatch(username):
            return _render_form("register.html", "Use 3–32 letters, digits, or underscores for the username.", 400)
        if email is None:
            return _render_form("register.html", "Enter a valid email address.", 400)
        if not 15 <= len(password) <= 128:
            return _render_form("register.html", "Use a password of 15–128 characters.", 400)

        password_hash = generate_password_hash(password)
        try:
            # The users table supplies the role. The form cannot override it.
            get_db(writable=True).execute(
                """
                INSERT INTO users (username, email, password_hash, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (username, email, password_hash, int(time())),
            )
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise
            return _render_form("register.html", "That username or email is already in use.", 409)
        return redirect(url_for("auth.login"), code=303)

    @auth.route("/login", methods=("GET", "POST"))
    def login():
        if request.method != "POST":
            return _render_form("login.html")

        email = _normalize_email(request.form.get("email", ""))
        password = request.form.get("password", "")
        if email is None or not 1 <= len(password) <= 128:
            return _render_form("login.html", "Invalid email or password.", 401)

        user = get_db().execute(
            "SELECT id, password_hash FROM users WHERE email = ?", (email,)
        ).fetchone()
        password_hash = user["password_hash"] if user else _dummy_password_hash()
        if not check_password_hash(password_hash, password) or user is None:
            return _render_form("login.html", "Invalid email or password.", 401)

        session.clear()
        session.permanent = True
        session["user_id"] = user["id"]
        session["expires_at"] = int(time()) + SESSION_SECONDS
        csrf_token()
        return redirect(url_for("index"), code=303)

    @auth.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("index"), code=303)

    @auth.get("/api/auth/me")
    def me():
        user = current_user(get_db)
        if user is None:
            return jsonify(error="authentication_required"), 401
        return jsonify(user=dict(user))

    return auth


def _render_form(template, error=None, status=200):
    return render_template(template, csrf_token=csrf_token(), error=error), status
