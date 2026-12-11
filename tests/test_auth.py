import re
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from werkzeug.security import check_password_hash

from backend import database
from backend.app import create_app


PASSWORD = "  Long demo password  "


class AuthTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "parking.sqlite3"
        database.initialize_database(self.path)
        self.app = create_app(self.path)
        self.app.config.update(TESTING=True, SECRET_KEY="test-only-signing-key", SESSION_COOKIE_SECURE=False)
        self.client = self.app.test_client()

    def token(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        match = re.search(rb'name="csrf_token" value="([A-Za-z0-9_-]+)"', response.data)
        self.assertIsNotNone(match)
        return match.group(1).decode("ascii")

    def register(self, **fields):
        data = {"username": " Alice ", "email": " ALICE@example.test ", "password": PASSWORD,
                "csrf_token": self.token("/register")}
        return self.client.post("/register", data=data | fields)

    def login(self, **fields):
        data = {"email": " ALICE@EXAMPLE.TEST ", "password": PASSWORD, "csrf_token": self.token("/login")}
        return self.client.post("/login", data=data | fields)

    def test_registration_normalizes_and_hashes_and_ignores_submitted_role(self):
        response = self.register(role="admin")
        self.assertEqual((response.status_code, response.location), (303, "/login"))
        with closing(database.connect(self.path)) as db:
            user = db.execute("SELECT username, email, password_hash, role FROM users").fetchone()
        self.assertEqual((user["username"], user["email"], user["role"]), ("Alice", "alice@example.test", "user"))
        self.assertNotEqual(user["password_hash"], PASSWORD)
        self.assertTrue(check_password_hash(user["password_hash"], PASSWORD))
        self.assertFalse(check_password_hash(user["password_hash"], PASSWORD.strip()))
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

    def test_case_insensitive_duplicate_username_and_email(self):
        self.assertEqual(self.register().status_code, 303)
        for fields in (
            {"username": "aLiCe", "email": "other@example.test"},
            {"username": "Other", "email": "ALICE@EXAMPLE.TEST"},
        ):
            with self.subTest(fields=fields):
                response = self.register(**fields)
                self.assertEqual(response.status_code, 409)
                self.assertNotIn(b"UNIQUE", response.data)

    def test_invalid_registration_fields_do_not_create_accounts(self):
        for fields in (
            {"username": "Al"}, {"username": "A" * 33}, {"username": "Alîce"},
            {"email": "alice"}, {"email": "alice@-example.test"}, {"email": "a..b@example.test"},
            {"password": "short"}, {"password": "a" * 129},
        ):
            with self.subTest(fields=fields):
                self.assertEqual(self.register(**fields).status_code, 400)
        with closing(database.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0)

    def test_login_persists_role_is_loaded_from_database_and_hash_is_excluded(self):
        self.assertEqual(self.register().status_code, 303)
        old_token = self.token("/login")
        response = self.login(role="admin")
        self.assertEqual((response.status_code, response.location), (303, "/"))
        cookie = response.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertNotIn("Secure", cookie)
        self.assertNotIn("Domain=", cookie)
        self.assertNotEqual(self.token("/"), old_token)
        response = self.client.get("/api/auth/me")
        self.assertEqual(response.get_json(), {
            "user": {"id": 1, "username": "Alice", "email": "alice@example.test", "role": "user"},
        })
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn("Set-Cookie", response.headers)
        with closing(database.connect(self.path)) as db:
            db.execute("UPDATE users SET role = 'admin' WHERE id = 1")
        self.assertEqual(self.client.get("/api/auth/me").get_json()["user"]["role"], "admin")

    def test_failed_logins_are_generic_and_do_not_create_a_session(self):
        self.register()
        for fields in ({"email": "nobody@example.test"}, {"password": "incorrect password"}):
            with self.subTest(fields=fields):
                response = self.login(**fields)
                self.assertEqual(response.status_code, 401)
                self.assertIn(b"Invalid email or password.", response.data)
                self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

    def test_fixed_session_deadline_is_not_renewed_by_activity(self):
        self.register()
        with patch("backend.auth.time", return_value=1_800_000_000) as clock:
            self.assertEqual(self.login().status_code, 303)
            clock.return_value += 8 * 60 * 60 - 1
            response = self.client.get("/api/auth/me")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("Set-Cookie", response.headers)
            clock.return_value += 1
            self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

    def test_logout_requires_post_and_clears_the_session(self):
        self.register()
        self.login()
        self.assertEqual(self.client.get("/logout").status_code, 405)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 200)
        response = self.client.post("/logout", data={"csrf_token": self.token("/")})
        self.assertEqual((response.status_code, response.location), (303, "/"))
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

    def test_every_auth_post_rejects_missing_incorrect_and_non_ascii_tokens(self):
        self.register()
        self.login()
        for path in ("/register", "/login", "/logout"):
            for data in ({}, {"csrf_token": "x" * 43}, {"csrf_token": "é" * 43}):
                with self.subTest(path=path, token=data.get("csrf_token")):
                    response = self.client.post(path, data=data)
                    self.assertEqual(response.status_code, 400)
                    self.assertIn(b"Invalid CSRF token", response.data)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 200)

    def test_auth_is_disabled_without_a_key_but_public_routes_still_work(self):
        self.app.config["SECRET_KEY"] = None
        for route in ("/register", "/login", "/api/auth/me"):
            self.assertEqual(self.client.get(route).status_code, 503)
        for route in ("/", "/api/health", "/api/parking/spots"):
            self.assertEqual(self.client.get(route).status_code, 200)

    def test_environment_configuration_enables_secure_cookie(self):
        with patch.dict("os.environ", {
            "SMART_PARKING_SECRET_KEY": "test-key-from-environment",
            "SMART_PARKING_SECURE_COOKIE": "1",
        }):
            app = create_app(self.path)
        response = app.test_client().get("/login", base_url="https://localhost")
        self.assertEqual(response.status_code, 200)
        self.assertIn("; Secure;", response.headers["Set-Cookie"])

    def test_database_connection_and_write_errors_are_generic(self):
        token = self.token("/register")
        details = f"SQL diagnostic at {self.path}"
        with patch("backend.database.connect", side_effect=sqlite3.OperationalError(details)):
            with self.assertLogs(self.app.logger, level="WARNING") as logs:
                response = self.client.post("/register", data={
                    "username": "Alice", "email": "alice@example.test", "password": PASSWORD, "csrf_token": token,
                })
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(details, response.get_data(as_text=True))
        self.assertNotIn(details, " ".join(logs.output))

        with closing(database.connect(self.path)) as db:
            db.execute("""
                CREATE TRIGGER reject_test_insert BEFORE INSERT ON users
                BEGIN
                    SELECT RAISE(ABORT, 'Internal test write diagnostic');
                END
            """)
        with self.assertLogs(self.app.logger, level="WARNING") as logs:
            response = self.register()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"Internal test write diagnostic", response.data)
        self.assertNotIn("Internal test write diagnostic", " ".join(logs.output))
