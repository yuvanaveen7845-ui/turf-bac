import os
import threading
from datetime import date, time
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import User
from bookings.models import Booking
from bookings import services as booking_services
from turfs.edge_cache import schedule_edge_slot_rewarm
from turfs.models import TimeSlot, Turf


class BuildReadinessAndColdStartTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.customer = User.objects.create_user(
            email="ready_customer@example.com",
            password="testpassword123",
            first_name="Ready",
            last_name="Customer",
            role="CUSTOMER",
        )
        self.admin = User.objects.create_superuser(
            email="ready_admin@example.com",
            password="testpassword123",
            first_name="Ready",
            last_name="Admin",
        )
        self.turf = Turf.objects.create(
            name="Readiness Test Turf",
            slug="readiness-test-turf",
            sport_type="FOOTBALL",
            description="Test pitch",
            location="Tiruppur",
            address="Test Address",
            base_price=Decimal("1000.00"),
            is_active=True,
        )
        self.future_date = date(2026, 12, 26)
        self.past_date = date(2026, 10, 4)
        self.slot_1 = TimeSlot.objects.create(
            turf=self.turf,
            date=self.future_date,
            start_time=time(18, 0),
            end_time=time(19, 0),
            status="AVAILABLE",
            price=Decimal("1000.00"),
        )

    def test_health_endpoints_return_awake_no_store(self):
        for path in ("/health", "/health/", "/api/health", "/api/health/"):
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json(), {"status": "awake"})
                self.assertEqual(resp.headers.get("Cache-Control"), "no-store")

    @override_settings(
        DEBUG=False,
        SECURE_SSL_REDIRECT=True,
        SECURE_REDIRECT_EXEMPT=[r"^health/?$", r"^api/health/?$"],
    )
    def test_health_endpoint_exempt_from_ssl_redirect(self):
        for path in ("/health", "/health/", "/api/health", "/api/health/"):
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json(), {"status": "awake"})

    def test_slot_availability_cache_headers_anonymous_vs_auth(self):
        avail_url = f"/api/turfs/{self.turf.id}/availability/?date={self.future_date}"
        schedule_url = f"/api/turfs/schedule/?date={self.future_date}"

        # Anonymous requests receive public edge-cacheable headers
        for url in (avail_url, schedule_url):
            with self.subTest(anonymous_url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(
                    resp.headers.get("Cache-Control"),
                    "public, max-age=15, s-maxage=30, stale-while-revalidate=604800",
                )
                vary_values = {v.strip() for v in (resp.headers.get("Vary") or "").split(",") if v.strip()}
                self.assertTrue({"Origin", "Authorization"}.issubset(vary_values))

        # Invalid Authorization header is rejected (401) and never marked publicly cacheable
        resp_auth_hdr = self.client.get(avail_url, HTTP_AUTHORIZATION="Bearer dummy-token")
        self.assertEqual(resp_auth_hdr.status_code, 401)
        self.assertNotIn("public", resp_auth_hdr.headers.get("Cache-Control") or "")

        # Authenticated customer JWT request must not be cached publicly
        from rest_framework_simplejwt.tokens import RefreshToken
        customer_token = str(RefreshToken.for_user(self.customer).access_token)
        resp_customer = self.client.get(avail_url, HTTP_AUTHORIZATION=f"Bearer {customer_token}")
        self.assertEqual(resp_customer.status_code, 200)
        self.assertEqual(resp_customer.headers.get("Cache-Control"), "private, no-store")

        # Authenticated admin/staff requests must not be cached publicly
        self.client.force_authenticate(user=self.admin)
        for url in (avail_url, schedule_url):
            with self.subTest(admin_url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.headers.get("Cache-Control"), "private, no-store")

    def test_unique_active_booking_slot_constraint_blocks_future_duplicates(self):
        Booking.objects.create(
            booking_id="FT-TEST-ACT-1",
            customer=self.customer,
            turf=self.turf,
            date=self.future_date,
            start_time=time(18, 0),
            end_time=time(19, 0),
            status="CONFIRMED",
        )

        # Duplicate active booking on/after 2026-12-25 must fail at DB layer
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Booking.objects.create(
                    booking_id="FT-TEST-ACT-2",
                    customer=self.customer,
                    turf=self.turf,
                    date=self.future_date,
                    start_time=time(18, 0),
                    end_time=time(19, 0),
                    status="CONFIRMED",
                )

        # Non-active / pending statuses must still be allowed
        for idx, allowed_status in enumerate(("PAYMENT_PENDING", "CANCELLED", "REFUNDED", "NO_SHOW")):
            Booking.objects.create(
                booking_id=f"FT-TEST-OK-{idx}",
                customer=self.customer,
                turf=self.turf,
                date=self.future_date,
                start_time=time(18, 0),
                end_time=time(19, 0),
                status=allowed_status,
            )

    def test_historical_duplicates_before_cutoff_do_not_break_constraint(self):
        # Mirrors production historical duplicate case prior to 2026-12-25
        for idx in range(2):
            Booking.objects.create(
                booking_id=f"FT-TEST-HIST-{idx}",
                customer=self.customer,
                turf=self.turf,
                date=self.past_date,
                start_time=time(18, 0),
                end_time=time(19, 0),
                status="COMPLETED",
            )
        self.assertEqual(
            Booking.objects.filter(turf=self.turf, date=self.past_date, start_time=time(18, 0)).count(),
            2,
        )

    def test_booking_api_returns_409_on_integrity_error(self):
        self.client.force_authenticate(user=self.customer)
        with patch(
            "bookings.views.BookingEngine.create_booking",
            side_effect=IntegrityError("duplicate key value violates unique constraint"),
        ):
            resp = self.client.post(
                reverse("booking_list_create"),
                {
                    "turf_id": self.turf.id,
                    "date": str(self.future_date),
                    "slot_ids": [self.slot_1.id],
                    "payment_type": "FULL",
                    "payment_method": "UPI",
                },
                format="json",
            )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json().get("error"), "SLOT_ALREADY_BOOKED")

    def test_edge_rewarm_noop_without_env_and_triggers_on_commit(self):
        # Safe no-op when EDGE_API_URL is unset
        with patch.dict(os.environ, {"EDGE_API_URL": ""}, clear=False):
            with patch("turfs.edge_cache.threading.Thread") as mock_thread:
                with self.captureOnCommitCallbacks(execute=True):
                    schedule_edge_slot_rewarm(self.turf.id, self.future_date)
                mock_thread.assert_not_called()

        # Triggers background request on commit when EDGE_API_URL and secret are set
        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False
        done = threading.Event()

        def fake_urlopen(req, timeout=5):
            self.assertEqual(req.get_method(), "POST")
            self.assertEqual(req.get_header("X-edge-refresh-secret"), "unit-secret")
            done.set()
            return mock_resp

        with patch.dict(
            os.environ,
            {"EDGE_API_URL": "https://edge.example.workers.dev", "EDGE_PURGE_SECRET": "unit-secret"},
            clear=False,
        ):
            with patch("turfs.edge_cache.urllib.request.urlopen", side_effect=fake_urlopen):
                with self.captureOnCommitCallbacks(execute=True):
                    schedule_edge_slot_rewarm(self.turf.id, self.future_date)
                self.assertTrue(done.wait(timeout=2.0), "Edge rewarm thread did not fire")

    def test_bookings_services_logger_is_defined(self):
        self.assertTrue(hasattr(booking_services, "logger"))

    def test_payments_and_reports_missing_imports_fixed(self):
        from payments import views as payment_views
        from reports import views as report_views
        self.assertTrue(hasattr(payment_views, "logger"))
        self.assertTrue(hasattr(payment_views, "Coupon"))
        self.assertTrue(hasattr(report_views, "transaction"))

    def _make_pending_booking_and_payment(self, suffix, slot=None, status="PAYMENT_PENDING", coupon_code=""):
        from payments.models import Payment
        target_slot = slot or self.slot_1
        booking = Booking.objects.create(
            booking_id=f"FT-RACE-{suffix}",
            customer=self.customer,
            turf=self.turf,
            date=self.future_date,
            start_time=target_slot.start_time,
            end_time=target_slot.end_time,
            status=status,
            coupon_code=coupon_code,
            final_amount=Decimal("1000.00"),
            amount_paid=Decimal("0.00"),
            balance_due=Decimal("1000.00"),
        )
        booking.slots.add(target_slot)
        payment = Payment.objects.create(
            payment_id=f"PAY-RACE-{suffix}",
            booking=booking,
            customer=self.customer,
            provider="RAZORPAY",
            provider_order_id=f"order_RACE_{suffix}",
            amount=Decimal("1000.00"),
            currency="INR",
            payment_method="UPI",
            payment_type="FULL",
            transaction_reference=f"TXN-RACE-{suffix}",
            status="PENDING",
        )
        return booking, payment

    def test_verify_payment_handles_unique_constraint_integrity_error_with_wallet_refund(self):
        # Active booking already owns (turf, future_date, 18:00), but slot_1 is still AVAILABLE
        # to force the DB unique_active_booking_slot IntegrityError path.
        Booking.objects.create(
            booking_id="FT-RACE-WIN-V",
            customer=self.admin,
            turf=self.turf,
            date=self.future_date,
            start_time=time(18, 0),
            end_time=time(19, 0),
            status="CONFIRMED",
        )
        booking, payment = self._make_pending_booking_and_payment("LOSE-V")
        before_bal = self.customer.customer_profile.wallet_balance

        self.client.force_authenticate(user=self.customer)
        with patch("payments.views.RazorpayService.verify_payment_signature", return_value=True):
            resp = self.client.post(
                "/api/payments/razorpay/verify/",
                {
                    "booking_id": booking.booking_id,
                    "razorpay_order_id": payment.provider_order_id,
                    "razorpay_payment_id": "pay_verify_race",
                    "razorpay_signature": "sig_ok",
                },
                format="json",
            )

        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json().get("code"), "SLOT_CLAIMED_REFUNDED_TO_WALLET")
        booking.refresh_from_db()
        payment.refresh_from_db()
        self.customer.customer_profile.refresh_from_db()
        self.assertEqual(booking.status, "CANCELLED")
        self.assertEqual(payment.status, "PAID")
        self.assertEqual(self.customer.customer_profile.wallet_balance, Decimal(str(before_bal)) + Decimal("1000.00"))

    def test_callback_idempotency_coupon_cancelled_and_integrity_error_refund(self):
        from promotions.models import Coupon
        from django.utils import timezone
        from datetime import timedelta

        # 1. Duplicate active booking forces IntegrityError in callback
        Booking.objects.create(
            booking_id="FT-RACE-WIN-CB",
            customer=self.admin,
            turf=self.turf,
            date=self.future_date,
            start_time=time(18, 0),
            end_time=time(19, 0),
            status="CONFIRMED",
        )
        booking_lose, payment_lose = self._make_pending_booking_and_payment("LOSE-CB")
        before_bal = self.customer.customer_profile.wallet_balance

        with patch("payments.views.RazorpayService.verify_payment_signature", return_value=True):
            resp = self.client.post(
                "/api/payments/razorpay/callback/",
                {
                    "razorpay_order_id": payment_lose.provider_order_id,
                    "razorpay_payment_id": "pay_cb_lose",
                    "razorpay_signature": "sig_ok",
                },
            )
        self.assertEqual(resp.status_code, 302)
        self.assertIn("SlotClaimedRefundedToWallet", resp["Location"])
        booking_lose.refresh_from_db()
        payment_lose.refresh_from_db()
        self.customer.customer_profile.refresh_from_db()
        self.assertEqual(booking_lose.status, "CANCELLED")
        self.assertEqual(payment_lose.status, "PAID")
        self.assertEqual(self.customer.customer_profile.wallet_balance, Decimal(str(before_bal)) + Decimal("1000.00"))

        # 2. Cancelled booking callback refunds to wallet and does not book slot
        slot_2 = TimeSlot.objects.create(
            turf=self.turf,
            date=self.future_date,
            start_time=time(19, 0),
            end_time=time(20, 0),
            status="AVAILABLE",
            price=Decimal("1000.00"),
        )
        booking_can, payment_can = self._make_pending_booking_and_payment("CAN-CB", slot=slot_2, status="CANCELLED")
        before_bal = self.customer.customer_profile.wallet_balance
        with patch("payments.views.RazorpayService.verify_payment_signature", return_value=True):
            resp_can = self.client.post(
                "/api/payments/razorpay/callback/",
                {
                    "razorpay_order_id": payment_can.provider_order_id,
                    "razorpay_payment_id": "pay_cb_can",
                    "razorpay_signature": "sig_ok",
                },
            )
        self.assertEqual(resp_can.status_code, 302)
        self.assertIn("BookingCancelledRefundedToWallet", resp_can["Location"])
        slot_2.refresh_from_db()
        self.customer.customer_profile.refresh_from_db()
        self.assertEqual(slot_2.status, "AVAILABLE")
        self.assertEqual(self.customer.customer_profile.wallet_balance, Decimal(str(before_bal)) + Decimal("1000.00"))

        # 3. Callback with coupon code increments usage without NameError and replay is idempotent
        coupon = Coupon.objects.create(
            code="CBRACE10",
            title="CB Race Coupon",
            discount_type="FIXED",
            discount_value=Decimal("10.00"),
            min_booking_amount=Decimal("100.00"),
            start_date=timezone.now().date() - timedelta(days=1),
            end_date=timezone.now().date() + timedelta(days=10),
        )
        booking_ok, payment_ok = self._make_pending_booking_and_payment("OK-CB", slot=slot_2, coupon_code=coupon.code)
        with patch("payments.views.RazorpayService.verify_payment_signature", return_value=True):
            resp_ok = self.client.post(
                "/api/payments/razorpay/callback/",
                {
                    "razorpay_order_id": payment_ok.provider_order_id,
                    "razorpay_payment_id": "pay_cb_ok",
                    "razorpay_signature": "sig_ok",
                },
            )
            # Replay must not double-add amount_paid
            resp_replay = self.client.post(
                "/api/payments/razorpay/callback/",
                {
                    "razorpay_order_id": payment_ok.provider_order_id,
                    "razorpay_payment_id": "pay_cb_ok",
                    "razorpay_signature": "sig_ok",
                },
            )
        self.assertEqual(resp_ok.status_code, 302)
        self.assertEqual(resp_replay.status_code, 302)
        booking_ok.refresh_from_db()
        coupon.refresh_from_db()
        self.assertEqual(booking_ok.status, "CONFIRMED")
        self.assertEqual(booking_ok.amount_paid, Decimal("1000.00"))
        self.assertEqual(coupon.usage_count, 1)

    def test_webhook_handles_integrity_error_and_cancelled_booking_with_wallet_refund(self):
        import json

        Booking.objects.create(
            booking_id="FT-RACE-WIN-WH",
            customer=self.admin,
            turf=self.turf,
            date=self.future_date,
            start_time=time(18, 0),
            end_time=time(19, 0),
            status="CONFIRMED",
        )
        booking_lose, payment_lose = self._make_pending_booking_and_payment("LOSE-WH")
        before_bal = self.customer.customer_profile.wallet_balance

        payload = {
            "event": "payment.captured",
            "id": "EVT-RACE-LOSE-WH",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_wh_lose",
                        "order_id": payment_lose.provider_order_id,
                        "amount": 100000,
                    }
                }
            },
        }
        with patch("payments.views.RazorpayService.verify_webhook_signature", return_value=True):
            resp = self.client.post(
                "/api/payments/razorpay/webhook/",
                data=json.dumps(payload),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json().get("status"), "processed")
        booking_lose.refresh_from_db()
        payment_lose.refresh_from_db()
        self.customer.customer_profile.refresh_from_db()
        self.assertEqual(booking_lose.status, "CANCELLED")
        self.assertEqual(payment_lose.status, "PAID")
        self.assertEqual(self.customer.customer_profile.wallet_balance, Decimal(str(before_bal)) + Decimal("1000.00"))

        # Cancelled booking webhook must not mark slot BOOKED
        slot_3 = TimeSlot.objects.create(
            turf=self.turf,
            date=self.future_date,
            start_time=time(20, 0),
            end_time=time(21, 0),
            status="AVAILABLE",
            price=Decimal("1000.00"),
        )
        booking_can, payment_can = self._make_pending_booking_and_payment("CAN-WH", slot=slot_3, status="CANCELLED")
        before_bal = self.customer.customer_profile.wallet_balance
        payload_can = {
            "event": "payment.captured",
            "id": "EVT-RACE-CAN-WH",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_wh_can",
                        "order_id": payment_can.provider_order_id,
                        "amount": 100000,
                    }
                }
            },
        }
        with patch("payments.views.RazorpayService.verify_webhook_signature", return_value=True):
            resp_can = self.client.post(
                "/api/payments/razorpay/webhook/",
                data=json.dumps(payload_can),
                content_type="application/json",
            )
        self.assertEqual(resp_can.status_code, 200)
        slot_3.refresh_from_db()
        payment_can.refresh_from_db()
        self.customer.customer_profile.refresh_from_db()
        self.assertEqual(slot_3.status, "AVAILABLE")
        self.assertEqual(payment_can.status, "PAID")
        self.assertEqual(self.customer.customer_profile.wallet_balance, Decimal(str(before_bal)) + Decimal("1000.00"))

    def test_walkin_razorpay_returns_409_on_integrity_error(self):
        self.client.force_authenticate(user=self.admin)
        with patch(
            "bookings.views.BookingEngine.create_booking",
            side_effect=IntegrityError("duplicate key value violates unique constraint"),
        ):
            resp = self.client.post(
                "/api/bookings/staff/walk-in/",
                {
                    "turf_id": self.turf.id,
                    "date": str(self.future_date),
                    "slot_ids": [self.slot_1.id],
                    "customer_name": "Walkin Test",
                    "customer_phone": "+919876543210",
                    "payment_method": "RAZORPAY",
                },
                format="json",
            )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json().get("error"), "SLOT_ALREADY_BOOKED")

    def test_record_offline_payment_schedules_edge_rewarm(self):
        booking, _ = self._make_pending_booking_and_payment("OFFLINE-REWARM")
        with patch("bookings.services.schedule_edge_slot_rewarm") as mock_rewarm:
            booking_services.BookingEngine.record_offline_payment(
                booking=booking,
                amount=Decimal("1000.00"),
                payment_method="CASH",
                collected_by=self.admin,
            )
        mock_rewarm.assert_called_once_with(self.turf.id, self.future_date)
