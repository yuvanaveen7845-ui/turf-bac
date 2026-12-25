import uuid
import re
import logging
from datetime import datetime, date
from rest_framework import status, views, permissions
from rest_framework.response import Response
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.db import IntegrityError, models

logger = logging.getLogger(__name__)

from .models import Booking
from turfs.models import Turf, TimeSlot
from .serializers import (
    BookingSerializer,
    CreateBookingSerializer,
    LockSlotSerializer,
    CancelBookingSerializer,
    RescheduleBookingSerializer,
)
from .services import BookingEngine
from pricing.engine import PricingEngine
from accounts.models import User
from accounts.permissions import IsStaffOrAdmin, IsAdmin
from realtime.events import publish_event


class PricePreviewView(views.APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        turf_id = request.data.get("turf_id")
        date_str = request.data.get("date")
        slot_ids = request.data.get("slot_ids", [])

        if not turf_id or not date_str or not slot_ids:
            return Response(
                {"error": "turf_id, date, and slot_ids are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        turf = get_object_or_404(Turf, pk=turf_id)
        try:
            date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            return Response(
                {"error": "Invalid date format."}, status=status.HTTP_400_BAD_REQUEST
            )

        slots = TimeSlot.objects.filter(id__in=slot_ids, turf=turf, date=date_obj)
        slot_items = [
            {"start_time": s.start_time, "end_time": s.end_time} for s in slots
        ]

        active_user = request.user if request.user.is_authenticated else None
        breakdown = PricingEngine.calculate_booking_total(
            turf=turf,
            date_obj=date_obj,
            slot_items=slot_items,
            user=active_user,
        )
        return Response(breakdown)


class LockSlotView(views.APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = LockSlotSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        turf = get_object_or_404(Turf, pk=data["turf_id"])
        active_user = request.user if request.user.is_authenticated else None
        lock_token = data.get("lock_token") or request.data.get("lock_token")

        success, result = BookingEngine.lock_slots(
            turf=turf,
            date_obj=data["date"],
            slot_ids=data["slot_ids"],
            user=active_user,
            lock_token=lock_token,
        )
        if not success:
            is_booked = "already booked" in str(result).lower()
            error_code = "SLOT_ALREADY_BOOKED" if is_booked else "SLOT_UNAVAILABLE"
            user_message = (
                "This slot was just booked by someone else."
                if is_booked
                else str(result)
            )
            return Response(
                {"error": error_code, "message": user_message},
                status=status.HTTP_409_CONFLICT,
            )

        # Broadcast live slot lock to all connected clients
        publish_event(
            channel="slots",
            event_type="SLOT_LOCKED",
            payload={
                "turf_id": str(turf.id),
                "date": str(data["date"]),
                "slot_ids": [str(s) for s in data["slot_ids"]],
                "locked_until": result.get("locked_until") if isinstance(result, dict) else None,
            },
        )

        lock_mins = int(result.get("lock_duration_seconds", 300) / 60) if isinstance(result, dict) else 5
        return Response(
            {
                "message": f"Slots temporarily reserved for {lock_mins} minutes.",
                "locked_until": result.get("locked_until"),
                "expires_at": result.get("expires_at"),
                "lock_duration_seconds": result.get("lock_duration_seconds", 300),
                "slot_ids": result.get("slot_ids", []),
                "locked_slots": result.get("locked_slots", []),
                "data": result,
            },
            status=status.HTTP_200_OK,
        )


class UnlockSlotView(views.APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = LockSlotSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        turf = get_object_or_404(Turf, pk=data["turf_id"])
        active_user = request.user if request.user.is_authenticated else None

        released_count = BookingEngine.unlock_slots(
            turf=turf,
            date_obj=data["date"],
            slot_ids=data["slot_ids"],
            user=active_user,
        )

        if released_count > 0:
            publish_event(
                channel="slots",
                event_type="SLOT_RELEASED",
                payload={
                    "turf_id": str(turf.id),
                    "date": str(data["date"]),
                    "slot_ids": [str(s) for s in data["slot_ids"]],
                },
            )

        return Response(
            {
                "message": f"Successfully released {released_count} slot hold(s).",
                "released_count": released_count,
            },
            status=status.HTTP_200_OK,
        )


class BookingListCreateView(views.APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        tab = request.query_params.get("tab", "upcoming")  # upcoming or past

        base_qs = (
            Booking.objects.all()
            if (user.role in ("STAFF", "ADMIN") or user.is_superuser)
            else Booking.objects.filter(customer=user)
        ).select_related(
            "turf", "customer", "qr_credential"
        ).prefetch_related(
            "slots", "refunds", "turf__facilities"
        )

        now_local = timezone.localtime(timezone.now())
        today = now_local.date()
        now_time = now_local.time()

        if user.role in ("STAFF", "ADMIN") or user.is_superuser:
            bookings = base_qs
            # Optional filters
            turf_filter = request.query_params.get("turf_id")
            if turf_filter:
                bookings = bookings.filter(turf_id=turf_filter)
            status_filter = request.query_params.get("status")
            if status_filter:
                bookings = bookings.filter(status=status_filter.upper())
            date_filter = request.query_params.get("date")
            if date_filter:
                bookings = bookings.filter(date=date_filter)
            if "tab" in request.query_params:
                tab_param = request.query_params.get("tab")
                if tab_param == "upcoming":
                    bookings = bookings.filter(
                        models.Q(date__gt=today) | models.Q(date=today, end_time__gte=now_time),
                        status__in=["CONFIRMED", "UPCOMING", "PAYMENT_PENDING", "CHECKED_IN", "IN_PROGRESS"],
                    ).order_by("date", "start_time")
                elif tab_param == "past":
                    bookings = bookings.filter(
                        models.Q(date__lt=today)
                        | models.Q(date=today, end_time__lt=now_time)
                        | models.Q(status__in=["COMPLETED", "CANCELLED", "NO_SHOW", "REFUNDED"])
                    ).order_by("-date", "-start_time")
        else:
            bookings = base_qs
            if tab == "upcoming":
                bookings = bookings.filter(
                    models.Q(date__gt=today) | models.Q(date=today, end_time__gte=now_time),
                    status__in=["CONFIRMED", "UPCOMING", "PAYMENT_PENDING", "CHECKED_IN", "IN_PROGRESS"],
                ).order_by("date", "start_time")
            else:
                bookings = bookings.filter(
                    models.Q(date__lt=today)
                    | models.Q(date=today, end_time__lt=now_time)
                    | models.Q(status__in=["COMPLETED", "CANCELLED", "NO_SHOW", "REFUNDED"])
                ).order_by("-date", "-start_time")

        serializer = BookingSerializer(bookings, many=True)
        return Response(serializer.data)

    def post(self, request):
        serializer = CreateBookingSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        turf = get_object_or_404(Turf, pk=data["turf_id"])

        target_user = request.user
        collected_by_actor = None
        if request.user.role in ("STAFF", "ADMIN") or request.user.is_superuser:
            customer_id = data.get("customer_id")
            customer_phone = (data.get("customer_phone") or "").strip()
            customer_name = (data.get("customer_name") or "").strip()
            customer_email = (data.get("customer_email") or "").strip()

            if customer_id:
                found_cust = User.objects.filter(id=customer_id).first()
                if found_cust:
                    target_user = found_cust
            elif customer_phone:
                clean_phone = User.canonicalize_phone(customer_phone)
                found_cust = (
                    User.objects.filter(phone=clean_phone).first()
                    or User.objects.filter(phone=customer_phone).first()
                )
                if not found_cust:
                    slug = re.sub(r"[^\d]", "", customer_phone) if customer_phone else timezone.now().strftime("%Y%m%d%H%M%S")
                    email = customer_email or f"walkin_{slug}_{uuid.uuid4().hex[:4]}@friendsturf.local"
                    target_user = User.objects.create(
                        email=email,
                        first_name=customer_name or "Walk-in Guest",
                        phone=clean_phone,
                        role="CUSTOMER",
                    )
                else:
                    if customer_name and found_cust.first_name in ("Walk-in Guest", "Guest Player", ""):
                        found_cust.first_name = customer_name
                        found_cust.save(update_fields=["first_name"])
                    target_user = found_cust
            elif customer_email:
                found_cust = User.objects.filter(email__iexact=customer_email).first()
                if not found_cust:
                    target_user = User.objects.create(
                        email=customer_email,
                        first_name=customer_name or customer_email.split("@")[0],
                        role="CUSTOMER",
                    )
                else:
                    target_user = found_cust
            collected_by_actor = request.user

        try:
            booking = BookingEngine.create_booking(
                turf=turf,
                date_obj=data["date"],
                slot_ids=data["slot_ids"],
                user=target_user,
                booking_type=data.get("booking_type", "REGULAR"),
                coupon_code=data.get("coupon_code"),
                payment_type=data.get("payment_type", "FULL"),
                payment_method=data.get("payment_method", "UPI"),
                notes=data.get("notes", ""),
                participants=data.get("participants", []),
                advance_amount=data.get("advance_amount"),
                collected_by=collected_by_actor,
            )
            # Broadcast booking confirmed
            publish_event(
                channel="slots",
                event_type="BOOKING_CONFIRMED",
                payload={
                    "booking_id": booking.booking_id,
                    "turf_id": str(turf.id),
                    "date": str(booking.date),
                    "slot_ids": [str(s.id) for s in booking.slots.all()],
                    "customer_name": booking.customer.full_name or booking.customer.email,
                    "amount_paid": float(booking.amount_paid),
                },
            )
            publish_event(
                channel="operations",
                event_type="OPERATIONS_UPDATE",
                payload={
                    "type": "NEW_BOOKING",
                    "booking_id": booking.booking_id,
                    "turf_name": turf.name,
                    "amount": float(booking.amount_paid),
                },
            )
            return Response(
                BookingSerializer(booking).data, status=status.HTTP_201_CREATED
            )
        except IntegrityError:
            return Response(
                {
                    "error": "SLOT_ALREADY_BOOKED",
                    "message": "This slot was just booked by someone else.",
                },
                status=status.HTTP_409_CONFLICT,
            )
        except ValueError as e:
            err_text = str(e)
            if any(
                phrase in err_text.lower()
                for phrase in ("already booked", "held by another", "under maintenance")
            ):
                return Response(
                    {
                        "error": "SLOT_ALREADY_BOOKED",
                        "message": "This slot was just booked by someone else."
                        if "already booked" in err_text.lower()
                        else err_text,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            return Response({"error": err_text}, status=status.HTTP_400_BAD_REQUEST)


class BookingDetailView(views.APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, identifier):
        # Allow lookup by id or booking_id — with eager loading to prevent N+1
        booking = (
            Booking.objects.select_related("turf", "customer")
            .prefetch_related("slots", "refunds")
            .filter(booking_id=identifier)
            .first()
        )
        if not booking:
            booking = (
                Booking.objects.select_related("turf", "customer")
                .prefetch_related("slots", "refunds")
                .filter(pk=identifier)
                .first()
            )
        if not booking:
            return Response(
                {"error": "Booking not found."}, status=status.HTTP_404_NOT_FOUND
            )

        # Check access permission
        if request.user.role == "CUSTOMER" and booking.customer != request.user:
            return Response(
                {"error": "Unauthorized access to this booking."},
                status=status.HTTP_403_FORBIDDEN,
            )

        return Response(BookingSerializer(booking).data)


class CancelBookingView(views.APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, identifier):
        booking = (
            Booking.objects.select_related("turf", "customer")
            .prefetch_related("slots")
            .filter(booking_id=identifier)
            .first()
        )
        if not booking and str(identifier).isdigit():
            booking = (
                Booking.objects.select_related("turf", "customer")
                .prefetch_related("slots")
                .filter(pk=int(identifier))
                .first()
            )
        if not booking:
            return Response(
                {"error": "Booking not found."}, status=status.HTTP_404_NOT_FOUND
            )

        if request.user.role == "CUSTOMER" and booking.customer != request.user:
            return Response(
                {"error": "Unauthorized."}, status=status.HTTP_403_FORBIDDEN
            )

        serializer = CancelBookingSerializer(data=request.data)
        serializer.is_valid()
        reason = serializer.validated_data.get(
            "reason", "Customer requested cancellation"
        )

        try:
            slot_ids = [str(s.id) for s in booking.slots.all()]
            turf_id = str(booking.turf_id)
            booking_date = str(booking.date)
            updated_booking = BookingEngine.cancel_booking(
                booking, request.user, reason
            )
            # Broadcast slot released
            publish_event(
                channel="slots",
                event_type="SLOT_RELEASED",
                payload={
                    "turf_id": turf_id,
                    "date": booking_date,
                    "slot_ids": slot_ids,
                    "booking_id": booking.booking_id,
                },
            )
            return Response(BookingSerializer(updated_booking).data)
        except IntegrityError:
            return Response(
                {
                    "error": "SLOT_ALREADY_BOOKED",
                    "message": "This slot was just booked by someone else.",
                },
                status=status.HTTP_409_CONFLICT,
            )
        except ValueError as e:
            err_text = str(e)
            if any(
                phrase in err_text.lower()
                for phrase in ("already booked", "held by another", "under maintenance")
            ):
                return Response(
                    {
                        "error": "SLOT_ALREADY_BOOKED",
                        "message": "This slot was just booked by someone else."
                        if "already booked" in err_text.lower()
                        else err_text,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            return Response({"error": err_text}, status=status.HTTP_400_BAD_REQUEST)


class RescheduleBookingView(views.APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, identifier):
        booking = (
            Booking.objects.select_related("turf", "customer")
            .prefetch_related("slots")
            .filter(booking_id=identifier)
            .first()
        )
        if not booking and str(identifier).isdigit():
            booking = (
                Booking.objects.select_related("turf", "customer")
                .prefetch_related("slots")
                .filter(pk=int(identifier))
                .first()
            )
        if not booking:
            return Response(
                {"error": "Booking not found."}, status=status.HTTP_404_NOT_FOUND
            )

        if request.user.role == "CUSTOMER" and booking.customer != request.user:
            return Response(
                {"error": "Unauthorized."}, status=status.HTTP_403_FORBIDDEN
            )

        serializer = RescheduleBookingSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        try:
            rescheduled = BookingEngine.reschedule_booking(
                booking=booking,
                new_date=data["new_date"],
                new_slot_ids=data["new_slot_ids"],
                user=request.user,
            )
            return Response(BookingSerializer(rescheduled).data)
        except IntegrityError:
            return Response(
                {
                    "error": "SLOT_ALREADY_BOOKED",
                    "message": "This slot was just booked by someone else.",
                },
                status=status.HTTP_409_CONFLICT,
            )
        except ValueError as e:
            err_text = str(e)
            if any(
                phrase in err_text.lower()
                for phrase in ("already booked", "held by another", "under maintenance")
            ):
                return Response(
                    {
                        "error": "SLOT_ALREADY_BOOKED",
                        "message": "This slot was just booked by someone else."
                        if "already booked" in err_text.lower()
                        else err_text,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            return Response({"error": err_text}, status=status.HTTP_400_BAD_REQUEST)


class StaffTodayBookingsView(views.APIView):
    permission_classes = [IsStaffOrAdmin]

    def get(self, request):
        today = timezone.now().date()
        bookings = (
            Booking.objects.filter(date=today)
            .select_related("turf", "customer")
            .prefetch_related("slots", "refunds")
            .order_by("start_time")
        )
        return Response(BookingSerializer(bookings, many=True).data)


class StaffWalkInBookingView(views.APIView):
    permission_classes = [IsStaffOrAdmin]

    def post(self, request):
        turf_id = request.data.get("turf_id")
        slot_ids = request.data.get("slot_ids", [])
        customer_name = (request.data.get("customer_name") or "Walk-in Guest").strip()
        customer_phone = (request.data.get("customer_phone") or "").strip()
        notes = request.data.get("notes", "")
        raw_payment_method = request.data.get("payment_method", "CASH").upper()
        if raw_payment_method not in ["CASH", "UPI", "CARD", "WALLET", "NET_BANKING", "RAZORPAY"]:
            payment_method = "CASH"
        else:
            payment_method = raw_payment_method

        turf = get_object_or_404(Turf, pk=turf_id)

        # Resolve date: from parameter, or inferred from slot, or today
        date_str = request.data.get("date")
        if date_str:
            try:
                date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                date_obj = timezone.now().date()
        elif slot_ids:
            first_slot = TimeSlot.objects.filter(id__in=slot_ids).first()
            date_obj = first_slot.date if first_slot else timezone.now().date()
        else:
            date_obj = timezone.now().date()

        # Find or create customer account
        guest_user = None
        customer_email = (request.data.get("customer_email") or "").strip()
        if customer_email and "@" in customer_email:
            guest_user = User.objects.filter(email__iexact=customer_email).first()

        if not guest_user and customer_phone:
            clean_phone = User.canonicalize_phone(customer_phone)
            guest_user = User.objects.filter(phone=clean_phone).first() or User.objects.filter(phone=customer_phone).first()

        if not guest_user:
            slug = re.sub(r"[^\d]", "", customer_phone) if customer_phone else timezone.now().strftime("%Y%m%d%H%M%S")
            email = customer_email if (customer_email and "@" in customer_email and not User.objects.filter(email__iexact=customer_email).exists()) else f"walkin_{slug}_{uuid.uuid4().hex[:4]}@friendsturf.local"
            guest_user = User.objects.create(
                email=email,
                first_name=customer_name or "Walk-in Guest",
                phone=customer_phone,
                role="CUSTOMER",
            )
        else:
            changed = False
            if customer_name and guest_user.first_name in ("Walk-in Guest", ""):
                guest_user.first_name = customer_name
                changed = True
            if customer_email and "@" in customer_email and guest_user.email.endswith("@friendsturf.local"):
                if not User.objects.filter(email__iexact=customer_email).exclude(pk=guest_user.pk).exists():
                    guest_user.email = customer_email
                    changed = True
            if changed:
                guest_user.save()

        # Walk-in via Razorpay: Create a PAYMENT_PENDING booking with server-calculated order
        if payment_method == "RAZORPAY":
            from payments.razorpay_client import RazorpayService
            from payments.models import Payment

            try:
                booking = BookingEngine.create_booking(
                    turf=turf,
                    date_obj=date_obj,
                    slot_ids=slot_ids,
                    user=guest_user,
                    booking_type="WALK_IN",
                    payment_type="PENDING",
                    payment_method="RAZORPAY",
                    notes=f"Walk-in digital checkout initiated by staff {request.user.email}. {notes}".strip(),
                    collected_by=request.user,
                )

                rzp_order = RazorpayService.create_order(
                    amount_in_rupees=booking.final_amount,
                    receipt_id=booking.booking_id,
                    notes={
                        "booking_id": booking.booking_id,
                        "type": "WALK_IN_RAZORPAY",
                        "customer_name": customer_name,
                        "turf_name": turf.name,
                    },
                )

                payment_id = Payment.generate_payment_id()
                payment = Payment.objects.create(
                    payment_id=payment_id,
                    booking=booking,
                    customer=guest_user,
                    provider="RAZORPAY",
                    provider_order_id=rzp_order["order_id"],
                    amount=booking.final_amount,
                    currency="INR",
                    payment_method="UPI",
                    payment_type="FULL",
                    transaction_reference=f"TXN-{booking.booking_id}-{uuid.uuid4().hex[:6].upper()}",
                    status="PENDING",
                    collected_by=request.user,
                    notes="Walk-in desk Razorpay intent",
                )

                return Response(
                    {
                        "booking": BookingSerializer(booking).data,
                        "booking_id": booking.booking_id,
                        "order_id": rzp_order["order_id"],
                        "amount": rzp_order["amount"],
                        "currency": rzp_order["currency"],
                        "key_id": rzp_order["key_id"],
                        "amount_to_pay": float(booking.final_amount),
                        "payment_id": payment.payment_id,
                    },
                    status=status.HTTP_201_CREATED,
                )
            except IntegrityError:
                return Response(
                    {
                        "error": "SLOT_ALREADY_BOOKED",
                        "message": "This slot was just booked by someone else.",
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            except ValueError as e:
                return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                logger.exception("Walk-in Razorpay error")
                return Response(
                    {
                        "error": "Payment gateway initialization failed for walk-in booking.",
                        "code": "PAYMENT_PROVIDER_UNAVAILABLE",
                    },
                    status=status.HTTP_502_BAD_GATEWAY,
                )

        # Walk-in via Offline (Cash / Counter UPI / Card / Wallet)
        payment_type = request.data.get("payment_type", "FULL")
        if payment_type not in ["FULL", "PARTIAL", "PENDING", "ON_ARRIVAL"]:
            payment_type = "FULL"
        if payment_type == "ON_ARRIVAL":
            payment_type = "PENDING"

        try:
            booking = BookingEngine.create_booking(
                turf=turf,
                date_obj=date_obj,
                slot_ids=slot_ids,
                user=guest_user,
                booking_type="WALK_IN",
                payment_type=payment_type,
                payment_method=payment_method,
                notes=f"Walk-in booked by staff {request.user.email}. {notes}".strip(),
                collected_by=request.user,
            )
            # Broadcast walk-in confirmed
            publish_event(
                channel="slots",
                event_type="BOOKING_CONFIRMED",
                payload={
                    "booking_id": booking.booking_id,
                    "turf_id": str(turf.id),
                    "date": str(booking.date),
                    "slot_ids": [str(s.id) for s in booking.slots.all()],
                    "customer_name": customer_name,
                    "amount_paid": float(booking.amount_paid),
                },
            )
            publish_event(
                channel="operations",
                event_type="OPERATIONS_UPDATE",
                payload={
                    "type": "WALK_IN_CREATED",
                    "booking_id": booking.booking_id,
                    "turf_name": turf.name,
                    "amount": float(booking.amount_paid),
                },
            )
            return Response(
                BookingSerializer(booking).data, status=status.HTTP_201_CREATED
            )
        except IntegrityError:
            return Response(
                {
                    "error": "SLOT_ALREADY_BOOKED",
                    "message": "This slot was just booked by someone else.",
                },
                status=status.HTTP_409_CONFLICT,
            )
        except ValueError as e:
            err_text = str(e)
            if any(
                phrase in err_text.lower()
                for phrase in ("already booked", "held by another", "under maintenance")
            ):
                return Response(
                    {
                        "error": "SLOT_ALREADY_BOOKED",
                        "message": "This slot was just booked by someone else."
                        if "already booked" in err_text.lower()
                        else err_text,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            return Response({"error": err_text}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.exception("Walk-in booking error")
            return Response(
                {"error": f"Failed to complete walk-in booking: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )


class RecordOfflinePaymentView(views.APIView):
    """
    Allows Staff/Admin to quickly record an offline payment (Cash, UPI, Card)
    against a booking in under 10 seconds.
    """
    permission_classes = [IsStaffOrAdmin]

    def post(self, request, identifier):
        booking = (
            Booking.objects.select_related("turf", "customer")
            .prefetch_related("slots", "refunds")
            .filter(booking_id=identifier)
            .first()
        )
        if not booking:
            booking = get_object_or_404(
                Booking.objects.select_related("turf", "customer")
                .prefetch_related("slots", "refunds"),
                pk=identifier,
            )

        amount = request.data.get("amount")
        payment_method = request.data.get("payment_method", "CASH").upper()
        reference_id = request.data.get("reference_id", "").strip()

        if not amount:
            return Response(
                {"error": "Payment amount is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            payment = BookingEngine.record_offline_payment(
                booking=booking,
                amount=amount,
                payment_method=payment_method,
                reference_id=reference_id,
                collected_by=request.user,
            )

            # Broadcast operations update
            publish_event(
                channel="operations",
                event_type="OPERATIONS_UPDATE",
                payload={
                    "type": "PAYMENT_RECORDED",
                    "booking_id": booking.booking_id,
                    "amount": float(payment.amount),
                    "method": payment_method,
                },
            )

            return Response(
                {
                    "message": f"Payment of ₹{payment.amount} recorded successfully.",
                    "booking": BookingSerializer(booking).data,
                },
                status=status.HTTP_200_OK,
            )
        except IntegrityError:
            return Response(
                {
                    "error": "SLOT_ALREADY_BOOKED",
                    "message": "This slot was just booked by someone else.",
                },
                status=status.HTTP_409_CONFLICT,
            )
        except ValueError as e:
            err_text = str(e)
            if any(
                phrase in err_text.lower()
                for phrase in ("already booked", "held by another", "under maintenance")
            ):
                return Response(
                    {
                        "error": "SLOT_ALREADY_BOOKED",
                        "message": "This slot was just booked by someone else."
                        if "already booked" in err_text.lower()
                        else err_text,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            return Response({"error": err_text}, status=status.HTTP_400_BAD_REQUEST)


class GuestPassLookupView(views.APIView):
    """
    Public lookup for players who booked without signing in:
    Allows retrieving their active/upcoming Match Passes by Booking ID (e.g. FT-26-XXXXXX)
    or by their 10-digit mobile number.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        query = str(request.data.get("query", "")).strip()
        if not query:
            return Response(
                {"error": "Please enter your Booking Reference (e.g. FT-26-...) or 10-digit Mobile Number."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        clean_phone = re.sub(r"[^\d]", "", query)
        bookings = []

        # 1. If format is a Booking ID
        if query.upper().startswith("FT-") or len(query) >= 8:
            direct_match = Booking.objects.filter(booking_id__iexact=query).select_related("turf", "customer").prefetch_related("slots").first()
            if direct_match:
                bookings.append(direct_match)

        # 2. If it's a mobile number (at least 10 digits)
        if len(clean_phone) >= 10:
            phone_matches = (
                Booking.objects.filter(customer__phone__endswith=clean_phone[-10:])
                .select_related("turf", "customer")
                .prefetch_related("slots")
                .order_by("-date", "-created_at")[:10]
            )
            for bm in phone_matches:
                if bm not in bookings:
                    bookings.append(bm)

        if not bookings:
            return Response(
                {
                    "message": "No match passes found matching your query. Please double-check your booking reference or phone number.",
                    "results": [],
                },
                status=status.HTTP_200_OK,
            )

        results = []
        for b in bookings:
            slots_list = list(b.slots.order_by("start_time"))
            start_t = slots_list[0].start_time.strftime("%H:%M") if slots_list else (b.start_time.strftime("%H:%M") if b.start_time else "")
            end_t = slots_list[-1].end_time.strftime("%H:%M") if slots_list else (b.end_time.strftime("%H:%M") if b.end_time else "")
            results.append({
                "booking_id": b.booking_id,
                "turf_name": b.turf.name if b.turf else "Arena Ground",
                "turf_location": b.turf.location if b.turf else "",
                "date": str(b.date),
                "start_time": start_t,
                "end_time": end_t,
                "status": b.status,
                "amount_paid": float(b.amount_paid),
                "balance_due": float(b.balance_due),
                "final_amount": float(b.final_amount),
                "customer_name": b.customer.get_full_name() or b.customer.first_name or "Player",
                "pass_url": f"/confirmation/{b.booking_id}",
            })

        return Response({"results": results}, status=status.HTTP_200_OK)


