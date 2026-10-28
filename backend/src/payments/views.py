from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from billing.models import Invoice
from billing.permissions import IsLandlord
from billing.serializers import InvoiceSerializer
from billing.services import InvoiceLockedError
from payments.models import BtcPaymentClaim
from payments.services import (
    BtcClaimError,
    BtcLineItemError,
    BtcNotEnabledError,
    BtcWatchCancelError,
    InvalidManualRailError,
    ManualSettlementError,
    PaymentLockError,
    _invoice_usd_owed,
    attach_btc_payment,
    cancel_btc_watch,
    check_btc_payment,
    enable_btc_payments,
    get_btc_usd_price,
    initiate_btc_watch,
    mark_line_item_paid_manually,
    resolve_btc_payment_claim,
    set_line_item_payment_lock,
    submit_btc_payment_claim,
)


class BtcSettingsView(APIView):
    """Reports and enables the landlord's BTC payment option."""

    permission_classes = [IsAuthenticated, IsLandlord]

    def get(self, request: Request) -> Response:
        return Response({"enabled": request.user.btc_payments_enabled})

    def post(self, request: Request) -> Response:
        if request.data.get("agree") is not True:
            return Response(
                {"detail": "You must confirm before enabling BTC payments."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        enable_btc_payments(request.user)
        return Response({"enabled": True})


class BtcPriceView(APIView):
    """Reports the current BTC/USD price for manual amount entry."""

    permission_classes = [IsAuthenticated, IsLandlord]

    def get(self, request: Request) -> Response:
        price = get_btc_usd_price()
        if price is None:
            return Response(
                {"detail": "BTC price is temporarily unavailable."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({"usd": price})


class InvoiceBtcAttachView(APIView):
    """Attaches a BTC address to an invoice as a landlord.

    The renter's payment amount is no longer set here — it's generated
    and rate-locked from the current market price once the renter
    starts paying (see `InvoiceBtcWatchView`).
    """

    permission_classes = [IsAuthenticated, IsLandlord]

    def post(self, request: Request, invoice_id: int) -> Response:
        invoice = get_object_or_404(
            Invoice,
            id=invoice_id,
            billing_period__landlord=request.user,
        )
        try:
            attach_btc_payment(
                invoice,
                request.data.get("address", ""),
                line_item_ids=request.data.get("line_items"),
            )
        except InvoiceLockedError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_409_CONFLICT
            )
        except (BtcNotEnabledError, BtcLineItemError) as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST
            )
        return Response(
            {
                "btc_address": invoice.btc_address,
                "btc_line_items": list(
                    invoice.btc_line_items.values_list("id", flat=True)
                ),
            }
        )


class InvoiceLineItemPaymentLockView(APIView):
    """Sets (or clears) a line item's payment-method lock as a landlord.

    The only way a rail may be taken off a charge -- see
    `payments.services.set_line_item_payment_lock`.
    """

    permission_classes = [IsAuthenticated, IsLandlord]

    def post(
        self, request: Request, invoice_id: int, line_item_id: int
    ) -> Response:
        invoice = get_object_or_404(
            Invoice,
            id=invoice_id,
            billing_period__landlord=request.user,
        )
        try:
            invoice = set_line_item_payment_lock(
                invoice, line_item_id, request.data.get("payment_lock", "")
            )
        except BtcLineItemError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST
            )
        except PaymentLockError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_409_CONFLICT
            )
        return Response(InvoiceSerializer(invoice).data)


class InvoiceLineItemMarkPaidView(APIView):
    """Records a landlord-attested payment taken outside either rail.

    Separate from `InvoiceLineItemPaymentLockView` on purpose -- this
    is a manual settlement, not a rail lock.
    """

    permission_classes = [IsAuthenticated, IsLandlord]

    def post(
        self, request: Request, invoice_id: int, line_item_id: int
    ) -> Response:
        invoice = get_object_or_404(
            Invoice,
            id=invoice_id,
            billing_period__landlord=request.user,
        )
        try:
            invoice = mark_line_item_paid_manually(
                invoice,
                line_item_id,
                request.data.get("rail", ""),
                request.data.get("note", ""),
            )
        except (BtcLineItemError, InvalidManualRailError) as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST
            )
        except ManualSettlementError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_409_CONFLICT
            )
        return Response(InvoiceSerializer(invoice).data)


def _btc_status_response(invoice: Invoice) -> Response:
    if invoice.btc_round_is_live:
        scoped_items = invoice.btc_round_line_items.all()
    else:
        scoped_items = invoice.btc_scope_line_items
    return Response(
        {
            "btc_address": invoice.btc_address,
            "btc_amount_sats": invoice.btc_amount_sats,
            "btc_watch_expires_at": invoice.btc_watch_expires_at,
            "btc_txid": invoice.btc_txid,
            "btc_settled_at": invoice.btc_settled_at,
            "remainder_owed_usd": invoice.remainder_owed_usd,
            "btc_owed_usd": _invoice_usd_owed(invoice),
            "status": invoice.status,
            "line_items": sorted(item.id for item in scoped_items),
        }
    )


class InvoiceBtcWatchView(APIView):
    """Starts (or restarts) the renter's BTC payment watch window."""

    permission_classes = [IsAuthenticated]

    def post(self, request: Request, invoice_id: int) -> Response:
        invoice = get_object_or_404(
            Invoice, id=invoice_id, billing_period__renter=request.user
        )
        pay_full = bool(request.data.get("pay_full", False))
        try:
            invoice = initiate_btc_watch(invoice, pay_full=pay_full)
        except BtcNotEnabledError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_409_CONFLICT
            )
        return _btc_status_response(invoice)


class InvoiceBtcStatusView(APIView):
    """Reports the renter's current BTC payment status with no side
    effects.

    Deliberately distinct from `InvoiceBtcCheckView`, which hits
    mempool.space on every call -- this is what lets the "Pay with
    BTC" panel open without minting a quote or spending against an
    undocumented rate limit just because a tab was opened.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request: Request, invoice_id: int) -> Response:
        invoice = get_object_or_404(
            Invoice, id=invoice_id, billing_period__renter=request.user
        )
        return _btc_status_response(invoice)


class InvoiceBtcCancelView(APIView):
    """Cancels the renter's live BTC quote at their own request.

    No landlord route exists for this -- a landlord must never
    interfere with a pending renter payment.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request: Request, invoice_id: int) -> Response:
        invoice = get_object_or_404(
            Invoice, id=invoice_id, billing_period__renter=request.user
        )
        try:
            invoice = cancel_btc_watch(invoice)
        except BtcWatchCancelError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_409_CONFLICT
            )
        return _btc_status_response(invoice)


class InvoiceBtcCheckView(APIView):
    """Polls mempool.space for the renter's BTC payment status.

    Hit by the renter's browser every 60 seconds while the "Pay with
    BTC" panel is open.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request: Request, invoice_id: int) -> Response:
        invoice = get_object_or_404(
            Invoice, id=invoice_id, billing_period__renter=request.user
        )
        invoice = check_btc_payment(invoice)
        return _btc_status_response(invoice)


class InvoiceBtcClaimSubmitView(APIView):
    """Lets a renter submit a BTC txid as a fallback when the automatic
    reconciliation on `InvoiceBtcCheckView` hasn't picked up their
    payment.
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "btc_claim_submit"

    def post(self, request: Request, invoice_id: int) -> Response:
        invoice = get_object_or_404(
            Invoice, id=invoice_id, billing_period__renter=request.user
        )
        try:
            claim = submit_btc_payment_claim(
                invoice, request.user, request.data.get("txid", "")
            )
        except BtcClaimError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST
            )
        return Response(
            {"id": claim.id, "txid": claim.txid, "status": claim.status},
            status=status.HTTP_201_CREATED,
        )


class InvoiceBtcClaimResolveView(APIView):
    """Lets a landlord accept or deny a renter's pending BTC txid claim.

    Accepting re-verifies the tx against the invoice's BTC address
    before crediting anything -- see
    `payments.services.resolve_btc_payment_claim`.
    """

    permission_classes = [IsAuthenticated, IsLandlord]

    def post(
        self, request: Request, invoice_id: int, claim_id: int
    ) -> Response:
        claim = get_object_or_404(
            BtcPaymentClaim,
            id=claim_id,
            invoice_id=invoice_id,
            invoice__billing_period__landlord=request.user,
        )
        try:
            resolve_btc_payment_claim(
                claim, request.user, bool(request.data.get("accept", False))
            )
        except BtcClaimError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_409_CONFLICT
            )
        claim.invoice.refresh_from_db()
        return Response(InvoiceSerializer(claim.invoice).data)
