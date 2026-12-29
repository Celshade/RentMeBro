"""Stripe payment, Connect onboarding, and webhook views.

Dormant while Stripe is disabled (v0.1): `payments/urls.py` doesn't
route to any of these, and nothing else may import this module. See
`payments.stripe_services`.
"""

import stripe
from django.conf import settings
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from billing.models import Invoice
from billing.permissions import IsLandlord
from billing.serializers import InvoiceSerializer
from payments.stripe_services import (
    CardCancelNotAllowedError,
    InvoiceAlreadyPaidError,
    LandlordNotOnboardedError,
    NothingLeftToChargeError,
    cancel_card_payment_attempt,
    create_payment_intent_for_invoice,
    handle_account_updated,
    handle_payment_intent_state_change,
    handle_payment_intent_succeeded,
    refresh_connect_status,
    start_connect_onboarding,
)

# PaymentIntent webhook events that change a card round's state without
# settling it -- dispatched to handle_payment_intent_state_change so
# stripe_round_expires_at stays accurate without waiting on a poll.
_INTENT_STATE_CHANGE_EVENTS = frozenset(
    {
        "payment_intent.requires_action",
        "payment_intent.processing",
        "payment_intent.payment_failed",
        "payment_intent.canceled",
    }
)


class InvoicePaymentIntentView(APIView):
    """Returns a Stripe PaymentIntent client_secret for the renter to pay."""

    permission_classes = [IsAuthenticated]

    def post(self, request: Request, invoice_id: int) -> Response:
        invoice = get_object_or_404(
            Invoice, id=invoice_id, billing_period__renter=request.user
        )
        if invoice.status == Invoice.Status.PAID:
            return Response(
                {"detail": "Invoice is already paid."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        pay_full = bool(request.data.get("pay_full", False))
        try:
            intent = create_payment_intent_for_invoice(
                invoice, pay_full=pay_full
            )
        except LandlordNotOnboardedError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST
            )
        except InvoiceAlreadyPaidError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST
            )
        except NothingLeftToChargeError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_409_CONFLICT
            )
        landlord = invoice.billing_period.landlord
        return Response(
            {
                "client_secret": intent.client_secret,
                "publishable_key": settings.STRIPE_PUBLISHABLE_KEY,
                "stripe_account_id": landlord.stripe_account_id,
                "intent_status": intent.status,
            }
        )


class InvoicePaymentCancelView(APIView):
    """Cancels the renter's in-flight Cash App attempt at their own
    request.

    No landlord route exists for this -- a landlord must never
    interfere with a pending renter payment.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request: Request, invoice_id: int) -> Response:
        invoice = get_object_or_404(
            Invoice, id=invoice_id, billing_period__renter=request.user
        )
        try:
            invoice = cancel_card_payment_attempt(invoice)
        except CardCancelNotAllowedError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_409_CONFLICT
            )
        return Response(InvoiceSerializer(invoice).data)


class ConnectOnboardingView(APIView):
    """Starts (or resumes) the landlord's Stripe Connect onboarding."""

    permission_classes = [IsAuthenticated, IsLandlord]

    def post(self, request: Request) -> Response:
        url = start_connect_onboarding(request.user)
        return Response({"onboarding_url": url})


class ConnectStatusView(APIView):
    """Reports the landlord's Stripe Connect onboarding status.

    Normally reads the DB-cached status kept in sync by the
    account.updated Connect webhook. Pass `?refresh=true` to pull the
    latest status directly from Stripe first, for callers that can't
    wait on webhook delivery (e.g. the onboarding return page).
    """

    permission_classes = [IsAuthenticated, IsLandlord]

    def get(self, request: Request) -> Response:
        if request.query_params.get("refresh") == "true":
            refresh_connect_status(request.user)
            request.user.refresh_from_db(fields=["stripe_charges_enabled"])
        return Response(
            {
                "connected": bool(request.user.stripe_account_id),
                "charges_enabled": request.user.stripe_charges_enabled,
            }
        )


class StripeWebhookView(APIView):
    """Receives Stripe events; no auth (Stripe calls this directly),
    signature verification stands in for auth instead.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request: Request) -> Response:
        payload = request.body
        sig_header = request.META.get("HTTP_STRIPE_SIGNATURE", "")

        try:
            event = stripe.Webhook.construct_event(
                payload, sig_header, settings.STRIPE_WEBHOOK_SECRET
            )
        except (ValueError, stripe.SignatureVerificationError):
            return Response(status=status.HTTP_400_BAD_REQUEST)

        if event["type"] == "payment_intent.succeeded":
            handle_payment_intent_succeeded(
                event["data"]["object"],
                connected_account_id=event.get("account"),
            )
        elif event["type"] in _INTENT_STATE_CHANGE_EVENTS:
            handle_payment_intent_state_change(
                event["data"]["object"],
                connected_account_id=event.get("account"),
            )

        return Response(status=status.HTTP_200_OK)


class ConnectWebhookView(APIView):
    """Receives Stripe Connect events (fired on connected accounts).

    Registered as a separate Dashboard webhook endpoint scoped to
    "events on connected accounts," with its own signing secret,
    since direct charges created on a connected account don't fire
    events on the platform's own webhook endpoint.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request: Request) -> Response:
        payload = request.body
        sig_header = request.META.get("HTTP_STRIPE_SIGNATURE", "")

        try:
            event = stripe.Webhook.construct_event(
                payload, sig_header, settings.STRIPE_CONNECT_WEBHOOK_SECRET
            )
        except (ValueError, stripe.SignatureVerificationError):
            return Response(status=status.HTTP_400_BAD_REQUEST)

        if event["type"] == "payment_intent.succeeded":
            handle_payment_intent_succeeded(
                event["data"]["object"],
                connected_account_id=event.get("account"),
            )
        elif event["type"] in _INTENT_STATE_CHANGE_EVENTS:
            handle_payment_intent_state_change(
                event["data"]["object"],
                connected_account_id=event.get("account"),
            )
        elif event["type"] == "account.updated":
            handle_account_updated(event["data"]["object"])

        return Response(status=status.HTTP_200_OK)
