import os
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from backend import database, parking_sessions, payments
from backend.app import create_app


NOW = 1_800_000_000
CSRF = "a" * 43


class PaymentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "parking.sqlite3"
        database.initialize_database(path)
        self.db = database.connect(path)
        self.addCleanup(self.db.close)
        self.db.executescript(f"""
            INSERT INTO users (username, email, password_hash, created_at)
            VALUES ('Alice', 'alice@example.test', 'mock', 1), ('Bob', 'bob@example.test', 'mock', 1);
            INSERT INTO vehicles (user_id, license_plate, created_at)
            VALUES (1, 'CJ12ABC', 1), (2, 'CJ12ABC', 1);
            UPDATE parking_spots SET is_occupied = 0, updated_at = 1;
            INSERT INTO parking_sessions (user_id, vehicle_id, license_plate, spot_id, entry_time, status) VALUES
                (1, 1, 'CJ12ABC', 1, {NOW - 60}, 'active'),
                (NULL, NULL, 'B123ABC', 2, {NOW - 60}, 'active');
            INSERT INTO parking_sessions (user_id, vehicle_id, license_plate, spot_id, entry_time, exit_time, status)
            VALUES (1, 1, 'CJ12ABC', 1, {NOW - 3600}, {NOW - 1800}, 'completed');
        """)
        clock = patch("backend.payments.time.time", return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        auth_clock = patch("backend.auth.time", side_effect=lambda: self.clock.return_value)
        auth_clock.start()
        self.addCleanup(auth_clock.stop)
        with patch.dict(os.environ):
            for name in ("SMART_PARKING_TARIFF_BANI_PER_HOUR", "SMART_PARKING_EXIT_GRACE_SECONDS"):
                os.environ.pop(name, None)
            self.app = create_app(path)
        self.app.config.update(TESTING=True, SECRET_KEY="payment-tests-only", SESSION_COOKIE_SECURE=False)
        self.alice = self.client_for(1)
        self.bob = self.client_for(2)
        self.guest = self.client_for()

    def client_for(self, user_id=None, csrf=CSRF):
        client = self.app.test_client()
        with client.session_transaction() as browser:
            browser["csrf_token"] = csrf
            if user_id is not None:
                browser.update(user_id=user_id, expires_at=NOW + 20_000)
        return client

    def account_quote(self, client=None):
        response = (client or self.alice).get("/api/reservations")
        self.assertEqual(response.status_code, 200)
        return response.get_json()["parking_sessions"][0]["quote"]

    def account_pay(self, quote, *, client=None, session_id=1, csrf=CSRF):
        return (client or self.alice).post(
            f"/api/parking/sessions/{session_id}/pay", data={"csrf_token": csrf, "quote": quote}
        )

    def lookup(self, plate="B123ABC", *, client=None, csrf=CSRF, reference=None):
        data = {"csrf_token": csrf, "license_plate": plate}
        if reference is not None:
            data["session_reference"] = reference
        return (client or self.guest).post(
            "/api/find-pay/lookup", data=data
        )

    def public_pay(self, quote, plate="B123ABC", *, client=None, csrf=CSRF):
        return (client or self.guest).post(
            "/api/find-pay/pay", data={"csrf_token": csrf, "license_plate": plate, "quote": quote}
        )

    def recorded_payments(self, session_id):
        return [tuple(row) for row in self.db.execute(
            "SELECT amount, paid_at, valid_until FROM payments WHERE session_id = ? ORDER BY id", (session_id,)
        )]

    def test_integer_rounding_at_exact_minute_boundaries(self):
        self.assertEqual(
            [payments.calculate_charge(seconds, 500) for seconds in (0, 1, 59, 60, 61, 120, 121, 3600, 3601)],
            [0, 9, 9, 9, 17, 17, 25, 500, 509],
        )
        self.assertEqual(payments.calculate_charge(60, 1), 1)

    def test_configuration_defaults_overrides_and_invalid_values(self):
        self.assertEqual(self.app.config["TARIFF_BANI_PER_HOUR"], 500)
        self.assertEqual(self.app.config["EXIT_GRACE_SECONDS"], 900)
        with patch.dict(os.environ, {
            "SMART_PARKING_TARIFF_BANI_PER_HOUR": "600", "SMART_PARKING_EXIT_GRACE_SECONDS": "120",
        }):
            self.assertEqual(payments.settings(), {"TARIFF_BANI_PER_HOUR": 600, "EXIT_GRACE_SECONDS": 120})
        for value in ("0", "5.5", "-1", "", "soon"):
            with self.subTest(value=value), patch.dict(os.environ, {"SMART_PARKING_EXIT_GRACE_SECONDS": value}):
                with self.assertRaisesRegex(ValueError, "SMART_PARKING_EXIT_GRACE_SECONDS"):
                    payments.settings()

    def test_account_payment_uses_confirmed_entry_and_keeps_allocation(self):
        self.app.config.update(TARIFF_BANI_PER_HOUR=600, EXIT_GRACE_SECONDS=120)
        response = self.account_pay(self.account_quote())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["payment_state"], "paid_valid")
        self.assertEqual(self.recorded_payments(1), [(10, NOW, NOW + 120)])
        self.assertEqual(self.db.execute("SELECT status FROM parking_sessions WHERE id = 1").fetchone()[0], "paid")
        spot = self.guest.get("/api/parking/spots").get_json()["spots"][0]
        self.assertEqual(spot["status"], "reserved")
        self.assertFalse(spot["is_available"])

    def test_exact_grace_deadline_and_additional_payments_include_grace(self):
        original_quote = self.account_quote()
        self.assertEqual(self.account_pay(original_quote).status_code, 200)
        self.clock.return_value = NOW + 899
        valid = self.alice.get("/api/reservations").get_json()["parking_sessions"][0]
        self.assertEqual((valid["payment_state"], valid["grace_seconds_remaining"], valid["amount_due_bani"]),
                         ("paid_valid", 1, 0))
        self.clock.return_value = NOW + 900
        overdue = self.alice.get("/api/reservations").get_json()["parking_sessions"][0]
        self.assertEqual((overdue["payment_state"], overdue["amount_due_bani"]), ("additional_due", 125))
        self.assertEqual(self.guest.get("/api/parking/spots").get_json()["spots"][0]["status"], "reserved")
        self.assertEqual(self.account_pay(original_quote).status_code, 409)
        self.assertEqual(self.account_pay(overdue["quote"]).status_code, 200)
        self.assertEqual(self.recorded_payments(1), [(9, NOW, NOW + 900), (125, NOW + 900, NOW + 1800)])

    def test_old_quote_within_signature_lifetime_cannot_pay_again_after_grace(self):
        self.app.config["EXIT_GRACE_SECONDS"] = 1
        original = self.account_quote()
        self.assertEqual(self.account_pay(original).status_code, 200)
        self.clock.return_value = NOW + 1
        overdue = self.alice.get("/api/reservations").get_json()["parking_sessions"][0]
        self.assertEqual(overdue["amount_due_bani"], 9)
        self.assertEqual(self.account_pay(original).status_code, 409)
        self.assertEqual(self.account_pay(overdue["quote"]).status_code, 200)
        self.assertEqual(len(self.recorded_payments(1)), 2)

    def test_stale_amount_requires_review_and_expired_quote_cannot_pay(self):
        original = self.account_quote()
        self.clock.return_value = NOW + 1
        self.assertEqual(self.account_pay(original).status_code, 409)
        self.assertEqual(self.recorded_payments(1), [])
        self.app.config["TARIFF_BANI_PER_HOUR"] = 1
        unchanged_amount_quote = self.account_quote()
        self.clock.return_value = NOW + payments.QUOTE_MAX_AGE + 2
        self.assertEqual(self.account_pay(unchanged_amount_quote).status_code, 409)
        self.assertEqual(self.account_pay(self.account_quote()).status_code, 200)
        self.assertEqual(self.recorded_payments(1)[0][0], 1)

    def test_my_parking_snapshot_shows_consumed_reservation_and_confirmed_session(self):
        vehicle_id = database.add_or_reactivate_vehicle(self.db, 1, "CJ34XYZ")
        reservation_id = database.reserve_for_account(self.db, 1, "P3", 60, vehicle_id=vehicle_id)
        hold = parking_sessions.authorize_entry(self.db, "CJ34XYZ")
        self.clock.return_value = NOW + 10
        session_id = parking_sessions.confirm_entry(self.db, hold["id"])
        snapshot = self.alice.get("/api/reservations").get_json()
        self.assertIn((reservation_id, "used"), [(row["id"], row["status"]) for row in snapshot["reservations"]])
        session = next(row for row in snapshot["parking_sessions"] if row["id"] == session_id)
        self.assertEqual((session["entry_time"], session["elapsed_seconds"], session["amount_due_bani"], session["quote"]),
                         (NOW + 10, 0, 0, None))

    def test_session_update_failure_rolls_back_payment(self):
        quote = self.account_quote()
        self.db.execute("""
            CREATE TRIGGER reject_test_payment BEFORE UPDATE OF status ON parking_sessions
            WHEN NEW.status = 'paid'
            BEGIN SELECT RAISE(ABORT, 'internal test payment failure'); END
        """)
        with self.assertLogs(self.app.logger, level="WARNING") as logs:
            response = self.account_pay(quote)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"internal test", response.data)
        self.assertNotIn("internal test", " ".join(logs.output))
        self.assertEqual(self.recorded_payments(1), [])
        self.assertEqual(self.db.execute("SELECT status FROM parking_sessions WHERE id = 1").fetchone()[0], "active")

    def test_account_ownership_csrf_and_completed_history(self):
        snapshot = self.alice.get("/api/reservations").get_json()
        self.assertEqual({row["id"] for row in snapshot["parking_sessions"]}, {1, 3})
        completed = next(row for row in snapshot["parking_sessions"] if row["id"] == 3)
        self.assertEqual((completed["payment_state"], completed["elapsed_seconds"], completed["quote"]),
                         ("completed", 1800, None))
        self.assertEqual(self.bob.get("/api/reservations").get_json()["parking_sessions"], [])
        quote = self.account_quote()
        self.assertEqual(self.account_pay(quote, client=self.bob).status_code, 404)
        self.assertEqual(self.account_pay(quote, client=self.guest).status_code, 401)
        self.assertEqual(self.account_pay(quote, session_id=3).status_code, 404)
        self.assertEqual(self.account_pay(quote, csrf="invalid").status_code, 400)
        self.assertEqual(self.account_pay("é" * 40).status_code, 409)
        self.assertEqual(self.recorded_payments(1), [])

    def test_public_page_creates_guest_csrf_token(self):
        response = self.app.test_client().get("/find-pay")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertRegex(response.data, rb'name="csrf_token" value="[A-Za-z0-9_-]{43}"')

    def test_public_lookup_payment_and_privacy(self):
        response = self.lookup(" b 123 abc ")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        data = response.get_json()
        self.assertEqual(set(data), {"license_plate", "elapsed_seconds", "amount_due_bani", "payment_state",
                                     "grace_seconds_remaining", "quote", "session_reference"})
        self.assertTrue(re.fullmatch(r"[a-f0-9]{64}", data["session_reference"]))
        self.assertEqual((data["license_plate"], data["elapsed_seconds"], data["amount_due_bani"]),
                         ("B123ABC", 60, 9))
        self.assertEqual(self.public_pay(data["quote"], client=self.alice).status_code, 200)
        self.assertEqual(self.recorded_payments(2), [(9, NOW, NOW + 900)])
        self.assertIsNone(self.db.execute("SELECT user_id FROM parking_sessions WHERE id = 2").fetchone()[0])
        self.assertEqual(self.lookup("CJ12ABC").status_code, 200)
        self.assertNotIn(b"alice", self.lookup("CJ12ABC").data.lower())
        self.assertEqual(self.lookup("CJ99ABC").status_code, 404)
        self.assertEqual(self.lookup("CJ12ABCM").status_code, 400)
        self.assertEqual(self.lookup(csrf="").status_code, 400)
        self.assertEqual(self.public_pay(data["quote"], csrf="").status_code, 400)

    def test_public_quote_is_browser_bound_and_cannot_target_reentry(self):
        data = self.lookup().get_json()
        other = self.client_for(csrf="b" * 43)
        self.assertEqual(self.public_pay(data["quote"], client=other, csrf="b" * 43).status_code, 409)
        self.db.execute("UPDATE parking_sessions SET status = 'completed', exit_time = ? WHERE id = 2", (NOW,))
        self.assertEqual(self.lookup().status_code, 404)
        self.clock.return_value = NOW + 60
        self.db.execute(
            "INSERT INTO parking_sessions (license_plate, spot_id, entry_time, status) VALUES ('B123ABC', 2, ?, 'active')",
            (NOW,),
        )
        self.assertEqual(self.public_pay(data["quote"]).status_code, 409)
        self.assertEqual(self.recorded_payments(4), [])
        replacement = self.lookup().get_json()
        self.assertNotEqual(data["session_reference"], replacement["session_reference"])
        self.assertEqual(self.public_pay(replacement["quote"]).status_code, 200)

    def test_concurrent_public_and_account_payment_share_one_charge(self):
        account_quote = self.account_quote()
        public_quote = self.lookup("CJ12ABC").get_json()["quote"]
        barrier = Barrier(2, timeout=5)

        def pay(public):
            barrier.wait()
            if public:
                return self.public_pay(public_quote, "CJ12ABC").status_code
            return self.account_pay(account_quote).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(pay, (True, False))), [200, 409])
        self.assertEqual(self.recorded_payments(1), [(9, NOW, NOW + 900)])

    def test_public_lookup_throttle(self):
        with patch.object(payments, "LOOKUPS_PER_MINUTE", 2), patch.object(payments.time, "monotonic", return_value=77):
            reference = self.lookup().get_json()["session_reference"]
            self.assertEqual(self.lookup(reference=reference).status_code, 200)
            limited = self.lookup(reference=reference)
            self.assertEqual(limited.status_code, 429)
            self.assertEqual(limited.headers["Retry-After"], "43")
        with patch.object(payments.time, "monotonic", return_value=120):
            self.assertEqual(self.lookup().status_code, 200)

    def test_public_refresh_stays_bound_to_original_session_and_browser(self):
        initial = self.lookup().get_json()
        reference = initial["session_reference"]
        refresh = self.lookup(reference=reference)
        self.assertEqual(refresh.status_code, 200)
        self.assertEqual(set(refresh.get_json()), set(initial))
        other = self.client_for(csrf="b" * 43)
        self.assertEqual(self.lookup(client=other, csrf="b" * 43, reference=reference).status_code, 404)
        self.assertEqual(self.lookup(reference="é" * 64).status_code, 404)

        self.db.execute("UPDATE parking_sessions SET status = 'completed', exit_time = ? WHERE id = 2", (NOW,))
        departed = self.lookup(reference=reference)
        self.assertEqual(departed.status_code, 404)
        self.db.execute(
            "INSERT INTO parking_sessions (license_plate, spot_id, entry_time, status) VALUES ('B123ABC', 2, ?, 'active')",
            (NOW,),
        )
        self.assertEqual(self.lookup(reference=reference).get_json(), departed.get_json())
        self.assertNotEqual(self.lookup().get_json()["session_reference"], reference)

    def test_completed_history_reports_sum_of_actual_payments_to_owner_only(self):
        self.assertEqual(self.account_pay(self.account_quote()).status_code, 200)
        self.clock.return_value = NOW + 900
        self.assertEqual(self.account_pay(self.account_quote()).status_code, 200)
        self.db.execute("UPDATE parking_sessions SET status = 'completed', exit_time = ? WHERE id = 1", (NOW + 900,))
        rows = self.alice.get("/api/reservations").get_json()["parking_sessions"]
        self.assertEqual({row["id"]: row["total_paid_bani"] for row in rows}, {1: 134, 3: 0})
        self.assertEqual(self.bob.get("/api/reservations").get_json()["parking_sessions"], [])
        self.assertNotIn("total_paid_bani", self.lookup().get_json())
