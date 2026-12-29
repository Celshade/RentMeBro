"""Stripe PaymentIntent creation, Connect onboarding, and webhook handling.

Dormant while Stripe is disabled (v0.1): nothing outside this module and
`payments.stripe_views` may import it, and this is the only module that
imports the `stripe` package. To re-enable, see the "Stripe disabled"
notes in `payments/services.py`, `payments/urls.py` and
`billing/views.py`.
"""

import logging
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal

import stripe
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.models import User
from billing.models import Invoice
from payments.models import InvoiceSettlement
from payments.services import _consume_btc_credit, resolve_settled_status

stripe.api_key = settings.STRIPE_SECRET_KEY

logger = logging.getLogger(__name__)

CARD_ROUND_WINDOW = timedelta(minutes=15)

# PaymentIntent statuses that can't back a new Elements confirmation;
# Stripe rejects Elements.create() with a client_secret pointing at
# one of these ("terminal state" error).
_TERMINAL_INTENT_STATUSES = frozenset({"succeeded", "canceled"})

# Statuses that mean "the renter has actually started paying" -- see
# `Invoice.card_round_is_live`. A PaymentIntent merely sitting at
# requires_payment_method blocks nothing.
_CARD_IN_FLIGHT_STATUSES = frozenset({"processing", "requires_action"})

# Statuses `create_payment_intent_for_invoice`'s reuse branch may
# safely re-price a stale intent for; anything else (e.g. `processing`)
# is real money in flight and must be left alone.
_REPRICEABLE_INTENT_STATUSES = frozenset(
    {"requires_payment_method", "requires_confirmation"}
)

# PaymentIntent statuses Stripe will actually let us cancel a Cash App
# Pay intent from. `processing` is excluded -- Cash App Pay doesn't
# support cancelling a push payment already in flight.
_CANCELABLE_INTENT_STATUSES = frozenset(
    {"requires_payment_method", "requires_confirmation", "requires_action"}
)


class LandlordNotOnboardedError(Exception):
    """The invoice's landlord hasn't finished Stripe Connect setup."""


class InvoiceAlreadyPaidError(Exception):
    """The invoice's PaymentIntent already succeeded on Stripe."""


class NothingLeftToChargeError(Exception):
    """Every unpaid item is locked to BTC; the card leg owes nothing."""


class CardCancelNotAllowedError(Exception):
    """The renter's in-flight card payment can't be cancelled."""


def _card_round_expiry(payment_intent: dict, now: datetime) -> datetime:
    """Works out when the renter's current card action window lapses.

    Reads the Cash App QR's true expiry off the PaymentIntent's
    `next_action` -- readable only once the intent reaches
    `requires_action` -- and falls back to `now + CARD_ROUND_WINDOW`
    when it's absent, unparseable, or already past. Returning the
    fallback in the already-past case (rather than the stale
    timestamp itself) gives natural backoff: at most one Stripe call
    per invoice per window, instead of a poll on every single retrieve.

    Args:
        payment_intent: The Stripe PaymentIntent payload (a dict, not
            a Stripe object).
        now: The current time, so callers share one clock reading.

    Returns:
        The expiry to store on `stripe_round_expires_at`.
    """
    next_action = payment_intent.get("next_action") or {}
    cashapp = next_action.get(
        "cashapp_handle_redirect_or_display_qr_code"
    ) or {}
    qr_code = cashapp.get("qr_code") or {}
    raw = qr_code.get("expires_at")
    if isinstance(raw, int):
        try:
            expiry = datetime.fromtimestamp(raw, tz=dt_timezone.utc)
        except (OverflowError, OSError, ValueError):
            expiry = None
        if expiry is not None and expiry > now:
            return expiry
    return now + CARD_ROUND_WINDOW


def _sync_card_intent_state(
    invoice: Invoice, payment_intent: dict, *, clear_round: bool = False
) -> None:
    """The single writer for `stripe_intent_status` and
    `stripe_round_expires_at`, so the webhook handlers, the `/pay/`
    reuse branch, and the poll can't drift on how an expiry is
    derived.

    Args:
        invoice: The invoice to update in place.
        payment_intent: The Stripe PaymentIntent payload (a dict, not
            a Stripe object -- callers pass `.to_dict()`).
        clear_round: Also empty `stripe_round_line_items`. Only ever
            set once Stripe has confirmed a terminal cancel, never
            speculatively.
    """
    intent_status = payment_intent.get("status", "")
    invoice.stripe_intent_status = intent_status
    if intent_status in _CARD_IN_FLIGHT_STATUSES:
        invoice.stripe_round_expires_at = _card_round_expiry(
            payment_intent, timezone.now()
        )
    else:
        invoice.stripe_round_expires_at = None
    invoice.save(
        update_fields=["stripe_intent_status", "stripe_round_expires_at"]
    )
    if clear_round:
        invoice.stripe_round_line_items.clear()


def create_payment_intent_for_invoice(
    invoice: Invoice, pay_full: bool = False,
) -> stripe.PaymentIntent:
    """Creates (or reuses) a Stripe PaymentIntent for an invoice.

    Cash App Pay is enabled as a payment method so the renter can pay
    with Cash App. The PaymentIntent is created directly on the
    landlord's connected Stripe Standard account (a "direct charge"),
    so funds settle straight to the landlord rather than passing
    through the platform's own balance.

    A stable idempotency_key (keyed on the invoice, not per-call) is
    passed to PaymentIntent.create so a retried request (e.g. the
    renter's browser re-firing the pay request before the first
    response lands) can't create a second PaymentIntent for the same
    invoice in the gap between the create() call succeeding and
    invoice.stripe_payment_intent_id being saved.

    A previously-created intent can end up in a terminal state without
    invoice.status reflecting it yet: 'canceled' (the renter abandoned
    or failed a prior attempt) or 'succeeded' (the webhook marking the
    invoice paid hasn't landed yet). Reusing a canceled intent would
    permanently strand the renter, since retrieve() alone never mints
    a new one, so a fresh intent is created instead, keyed off the
    stale intent's id so concurrent requests still collapse onto the
    same replacement instead of racing to create two. A succeeded
    intent instead means the invoice just hasn't been reconciled yet,
    so that's done inline rather than making the renter wait on the
    webhook.

    An intent still open for confirmation (`requires_payment_method`
    or `requires_confirmation`) is re-priced in place if the billed
    amount has since changed -- a settled BTC round or a switched
    `pay_full` choice -- since Stripe Elements is already showing the
    renter this intent's client_secret. An intent past that point
    (`processing`) is real money in flight and is never touched.

    Bills `stripe_portion_usd` by default -- the expected card
    portion, which excludes whatever's scoped to BTC -- or
    `card_full_owed_usd` when `pay_full` is set, letting the renter
    pay everything still card-payable in one charge regardless of the
    landlord's BTC expectation. Either way, only a `payment_lock='btc'`
    item is ever excluded outright.

    Args:
        invoice: The invoice to create a PaymentIntent for.
        pay_full: Bill `card_full_owed_usd` instead of
            `stripe_portion_usd`.

    Returns:
        The Stripe PaymentIntent (existing, if one was already created
        and still usable).

    Raises:
        LandlordNotOnboardedError: The landlord hasn't completed
            Stripe Connect onboarding yet.
        InvoiceAlreadyPaidError: The invoice's prior PaymentIntent
            already succeeded; the invoice has now been reconciled.
        NothingLeftToChargeError: Every unpaid item is locked to BTC,
            so the card leg has nothing left to bill.
    """
    landlord = invoice.billing_period.landlord
    if not landlord.stripe_charges_enabled:
        raise LandlordNotOnboardedError(
            "Landlord hasn't finished payment setup yet."
        )

    billed_items = (
        invoice.card_full_line_items
        if pay_full
        else invoice.stripe_scope_line_items
    )
    amount_usd = (
        invoice.card_full_owed_usd if pay_full else invoice.stripe_portion_usd
    )
    amount_cents = int(amount_usd * 100)

    idempotency_key = f"invoice-{invoice.id}-intent"
    if invoice.stripe_payment_intent_id:
        intent = stripe.PaymentIntent.retrieve(
            invoice.stripe_payment_intent_id,
            stripe_account=landlord.stripe_account_id,
        )
        if intent.status not in _TERMINAL_INTENT_STATUSES:
            if intent.status in _REPRICEABLE_INTENT_STATUSES:
                if intent.amount != amount_cents:
                    intent = stripe.PaymentIntent.modify(
                        intent.id,
                        amount=amount_cents,
                        stripe_account=landlord.stripe_account_id,
                    )
                # Re-set even when the amount is unchanged -- a
                # landlord re-scope that leaves the total the same
                # (swapping a payment_lock, moving an item between
                # rails) must not leave this snapshot stale.
                invoice.stripe_round_line_items.set(billed_items)
            else:
                logger.warning(
                    "Invoice %s has a %s PaymentIntent; leaving it alone.",
                    invoice.id, intent.status,
                )
            _sync_card_intent_state(invoice, intent.to_dict())
            return intent
        if intent.status == "succeeded":
            handle_payment_intent_succeeded(
                intent.to_dict(),
                connected_account_id=landlord.stripe_account_id,
            )
            raise InvoiceAlreadyPaidError("Invoice is already paid.")
        idempotency_key = (
            f"invoice-{invoice.id}-intent-retry-"
            f"{invoice.stripe_payment_intent_id}"
        )

    if amount_cents <= 0:
        raise NothingLeftToChargeError(
            "The landlord has set this invoice to be paid in BTC."
        )
    intent = stripe.PaymentIntent.create(
        amount=amount_cents,
        currency="usd",
        payment_method_types=["cashapp"],
        metadata={"invoice_id": str(invoice.id)},
        stripe_account=landlord.stripe_account_id,
        idempotency_key=idempotency_key,
    )
    invoice.stripe_payment_intent_id = intent.id
    invoice.save(update_fields=["stripe_payment_intent_id"])
    invoice.stripe_round_line_items.set(billed_items)
    _sync_card_intent_state(invoice, intent.to_dict())
    return intent


def handle_payment_intent_succeeded(
    payment_intent: dict, connected_account_id: str | None = None
) -> None:
    """Settles the card leg of the invoice a succeeded PaymentIntent
    refers to.

    Creates one `InvoiceSettlement` row for the round (keyed on
    (invoice, stripe_payment_intent_id), so Stripe's at-least-once
    webhook redelivery can't create a second row), covering whichever
    items `stripe_round_line_items` was snapshotted to when the intent
    was created -- falling back to `stripe_scope_line_items` for an
    intent created before this snapshot existed. Settling only means
    PAID once every line item has a settlement; on a split invoice it
    means PARTIAL until the BTC side lands too.

    Standard Connect accounts are landlord-owned, so a landlord has
    real API access to their own account and could otherwise submit a
    PaymentIntent with a forged metadata.invoice_id pointing at an
    invoice that isn't theirs. Requiring the event's connected account
    to match the invoice's actual landlord closes that off.

    Args:
        payment_intent: The Stripe PaymentIntent event payload; its
            metadata.invoice_id links it back to our Invoice. Falls
            back to invoice.stripe_payment_intent_id if 'id' is
            missing (many tests omit it).
        connected_account_id: The connected account the event fired
            on (event['account']), or None for a platform-account
            event.
    """
    invoice_id = payment_intent.get("metadata", {}).get("invoice_id")
    if not invoice_id:
        return
    invoice = (
        Invoice.objects.filter(id=invoice_id)
        .select_related("billing_period__landlord")
        .first()
    )
    if invoice is None:
        return
    landlord = invoice.billing_period.landlord
    if connected_account_id != landlord.stripe_account_id:
        return

    with transaction.atomic():
        billed_items = list(invoice.stripe_round_line_items.all())
        if not billed_items:
            billed_items = invoice.stripe_scope_line_items
        intent_id = payment_intent.get("id") or invoice.stripe_payment_intent_id

        if invoice.stripe_settled_at is None:
            invoice.stripe_settled_at = timezone.now()
        invoice.stripe_intent_status = "succeeded"
        invoice.stripe_round_expires_at = None
        invoice.stripe_round_line_items.clear()
        invoice._prefetched_objects_cache = {}

        credited_txid, credited_usd = _consume_btc_credit(
            invoice, billed_items
        )

        settlement, created = InvoiceSettlement.objects.get_or_create(
            invoice=invoice,
            rail=InvoiceSettlement.Rail.CARD,
            stripe_payment_intent_id=intent_id,
            defaults={
                "amount_usd": sum(
                    (item.amount for item in billed_items), Decimal(0)
                ),
                "credited_txid": credited_txid,
                "credited_usd": credited_usd,
                "settled_at": timezone.now(),
            },
        )
        if created:
            settlement.line_items.set(billed_items)

        invoice.status = resolve_settled_status(invoice)
        invoice.save(
            update_fields=[
                "status", "stripe_settled_at", "stripe_intent_status",
                "stripe_round_expires_at", "remainder_owed_usd",
                "btc_credited_txid", "btc_credited_usd",
            ]
        )


def handle_payment_intent_state_change(
    payment_intent: dict, connected_account_id: str | None = None
) -> None:
    """Syncs an invoice's card round to a non-`succeeded` PaymentIntent
    event: `requires_action`, `processing`, `payment_failed`, or
    `canceled`.

    Mirrors `handle_payment_intent_succeeded`'s invoice lookup and
    ownership check, plus one extra guard: the event's `id` must match
    the invoice's *current* intent, so a superseded intent's late
    `canceled` can't clobber a live round started since.

    Args:
        payment_intent: The Stripe PaymentIntent event payload.
        connected_account_id: The connected account the event fired
            on (event['account']), or None for a platform-account
            event.
    """
    invoice_id = payment_intent.get("metadata", {}).get("invoice_id")
    if not invoice_id:
        return
    invoice = (
        Invoice.objects.filter(id=invoice_id)
        .select_related("billing_period__landlord")
        .first()
    )
    if invoice is None:
        return
    landlord = invoice.billing_period.landlord
    if connected_account_id != landlord.stripe_account_id:
        return
    if payment_intent.get("id") != invoice.stripe_payment_intent_id:
        return
    _sync_card_intent_state(
        invoice, payment_intent,
        clear_round=payment_intent.get("status") == "canceled",
    )


def start_connect_onboarding(landlord: User) -> str:
    """Creates (if needed) the landlord's connected account and returns
    a one-time Stripe-hosted onboarding URL.

    Args:
        landlord: The landlord to onboard.

    Returns:
        The onboarding URL to redirect the landlord to.
    """
    if not landlord.stripe_account_id:
        account = stripe.Account.create(type="standard")
        landlord.stripe_account_id = account.id
        landlord.save(update_fields=["stripe_account_id"])

    account_link = stripe.AccountLink.create(
        account=landlord.stripe_account_id,
        type="account_onboarding",
        refresh_url=f"{settings.FRONTEND_URL}/landlord/stripe/refresh",
        return_url=f"{settings.FRONTEND_URL}/landlord/stripe/return",
    )
    return account_link.url


def refresh_connect_status(landlord: User) -> None:
    """Pulls the landlord's connected account status directly from
    Stripe and syncs it, instead of relying solely on the account.updated
    webhook.

    Used when the landlord lands back on our return URL from Stripe
    Connect onboarding, since webhook delivery can lag behind (or, in
    local dev without `stripe listen` running, never arrive at all).

    Args:
        landlord: The landlord to refresh. No-op if they haven't
            started onboarding yet.
    """
    if not landlord.stripe_account_id:
        return
    account = stripe.Account.retrieve(landlord.stripe_account_id)
    handle_account_updated(account)


def handle_account_updated(account: dict) -> None:
    """Syncs a connected account's charges_enabled flag to its landlord.

    Args:
        account: The Stripe Account event payload for a connected
            account (event['data']['object']).
    """
    try:
        User.objects.filter(stripe_account_id=account["id"]).update(
            stripe_charges_enabled=bool(account["charges_enabled"])
        )
    except KeyError:
        logger.warning(
            "account.updated payload missing 'id' or 'charges_enabled': %r",
            account,
        )


def refresh_card_payment_state(invoice: Invoice) -> Invoice:
    """Polls Stripe for an in-flight card round's current status.

    Narrow and card-only: it never touches the BTC side or calls
    `_reconcile_lapsed_watch`. That's what lets it double as the
    read-path self-heal in `InvoiceViewSet.retrieve`
    (`billing/views.py`), which must not trigger a BTC watch
    reconciliation -- that belongs to the renter explicitly restarting
    a watch, not to a landlord (or renter) merely opening a page.

    Args:
        invoice: The invoice to refresh. No-op if there's no
            in-flight card round.

    Returns:
        The refreshed invoice.
    """
    if (
        not invoice.stripe_payment_intent_id
        or invoice.stripe_intent_status in _TERMINAL_INTENT_STATUSES
    ):
        return invoice
    landlord = invoice.billing_period.landlord
    try:
        intent = stripe.PaymentIntent.retrieve(
            invoice.stripe_payment_intent_id,
            stripe_account=landlord.stripe_account_id,
        )
    except stripe.StripeError:
        logger.warning(
            "Stripe retrieve failed refreshing invoice %s",
            invoice.id,
            exc_info=True,
        )
        return invoice
    if intent.status == "succeeded":
        handle_payment_intent_succeeded(
            intent.to_dict(), connected_account_id=landlord.stripe_account_id,
        )
        invoice.refresh_from_db()
    elif intent.status != invoice.stripe_intent_status:
        _sync_card_intent_state(invoice, intent.to_dict())
    return invoice


def cancel_card_payment_attempt(invoice: Invoice) -> Invoice:
    """Calls off the renter's in-flight Cash App attempt at their own
    request.

    Retrieves the intent fresh before cancelling so a payment that
    actually succeeded moments ago settles inline instead of surfacing
    a confusing Stripe error, and so a payment that has moved to
    `processing` is reported as uncancellable rather than attempted.

    Args:
        invoice: The invoice whose card round should be cancelled.

    Returns:
        The refreshed invoice, with the round cleared.

    Raises:
        CardCancelNotAllowedError: There's nothing to cancel, the
            round already succeeded, is `processing`, or Stripe
            refuses the cancel outright (e.g. a race where the renter
            approved between our retrieve and our cancel).
    """
    if not invoice.stripe_payment_intent_id:
        raise CardCancelNotAllowedError("There is no payment to cancel.")
    landlord = invoice.billing_period.landlord
    intent = stripe.PaymentIntent.retrieve(
        invoice.stripe_payment_intent_id,
        stripe_account=landlord.stripe_account_id,
    )
    if intent.status == "succeeded":
        handle_payment_intent_succeeded(
            intent.to_dict(), connected_account_id=landlord.stripe_account_id,
        )
        raise CardCancelNotAllowedError(
            "This payment already went through and can't be cancelled."
        )
    if intent.status not in _CANCELABLE_INTENT_STATUSES:
        _sync_card_intent_state(invoice, intent.to_dict())
        raise CardCancelNotAllowedError(
            "This payment is already going through and can't be"
            " called off."
        )
    try:
        intent = stripe.PaymentIntent.cancel(
            invoice.stripe_payment_intent_id,
            stripe_account=landlord.stripe_account_id,
        )
    except stripe.InvalidRequestError as exc:
        raise CardCancelNotAllowedError(
            "This payment could not be cancelled."
        ) from exc
    _sync_card_intent_state(invoice, intent.to_dict(), clear_round=True)
    return invoice
