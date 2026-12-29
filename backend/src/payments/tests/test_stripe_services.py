"""Tests for the dormant Stripe card rail (`payments.stripe_services`).

Skipped wholesale when the optional `stripe` dependency group isn't
installed.
"""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from django.utils import timezone

pytest.importorskip("stripe")

import stripe  # noqa: E402

from accounts.tests.factories import LandlordFactory  # noqa: E402
from billing.models import Invoice, InvoiceLineItem  # noqa: E402
from billing.tests.factories import (  # noqa: E402
    BillingPeriodFactory,
    InvoiceFactory,
    InvoiceLineItemFactory,
)
from payments.models import InvoiceSettlement  # noqa: E402
from payments.services import (  # noqa: E402
    attach_btc_payment,
    check_btc_payment,
    initiate_btc_watch,
    resolve_settled_status,
)
from payments.stripe_services import (  # noqa: E402
    CARD_ROUND_WINDOW,
    CardCancelNotAllowedError,
    InvoiceAlreadyPaidError,
    LandlordNotOnboardedError,
    _card_round_expiry,
    cancel_card_payment_attempt,
    create_payment_intent_for_invoice,
    handle_account_updated,
    handle_payment_intent_state_change,
    handle_payment_intent_succeeded,
    refresh_card_payment_state,
    start_connect_onboarding,
)

pytestmark = pytest.mark.django_db


def _onboarded_invoice(**kwargs) -> Invoice:
    landlord = LandlordFactory(
        stripe_account_id="acct_landlord", stripe_charges_enabled=True
    )
    billing_period = BillingPeriodFactory(landlord=landlord)
    return InvoiceFactory(billing_period=billing_period, **kwargs)


def _btc_enabled_invoice(**kwargs) -> Invoice:
    landlord = LandlordFactory(btc_payments_enabled=True)
    billing_period = BillingPeriodFactory(landlord=landlord)
    return InvoiceFactory(billing_period=billing_period, **kwargs)


def _two_line_item_invoice(**kwargs) -> tuple[Invoice, InvoiceLineItem]:
    """A $1000 rent + $200 gas invoice, returned with its gas line item.

    Gas is the charge these tests scope BTC to, leaving $1000 of rent
    for the card leg.
    """
    invoice = _btc_enabled_invoice(**kwargs)
    InvoiceLineItemFactory(
        invoice=invoice,
        amount=Decimal("1000.00"),
        kind=InvoiceLineItem.Kind.RENT,
    )
    gas = InvoiceLineItemFactory(
        invoice=invoice,
        amount=Decimal("200.00"),
        kind=InvoiceLineItem.Kind.GAS,
    )
    return invoice, gas


class TestCreatePaymentIntentForInvoice:
    def test_creates_new_intent_and_persists_id(self, mocker):
        invoice = _onboarded_invoice()
        InvoiceLineItemFactory(invoice=invoice, amount=Decimal("123.45"))
        fake_intent = MagicMock(
            id="pi_new123", client_secret="secret",
            status="requires_payment_method",
        )
        fake_intent.to_dict.return_value = {
            "status": "requires_payment_method"
        }
        mock_create = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.create",
            return_value=fake_intent,
        )
        mock_retrieve = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve"
        )

        result = create_payment_intent_for_invoice(invoice)

        assert result is fake_intent
        mock_create.assert_called_once_with(
            amount=12345,
            currency="usd",
            payment_method_types=["cashapp"],
            metadata={"invoice_id": str(invoice.id)},
            stripe_account="acct_landlord",
            idempotency_key=f"invoice-{invoice.id}-intent",
        )
        mock_retrieve.assert_not_called()
        invoice.refresh_from_db()
        assert invoice.stripe_payment_intent_id == "pi_new123"

    def test_charges_only_the_card_portion_of_a_split_invoice(self, mocker):
        """Billing the full total alongside a line-item-scoped BTC
        address would charge the BTC-covered line item twice.
        """
        invoice = _onboarded_invoice()
        InvoiceLineItemFactory(invoice=invoice, amount=Decimal("1000.00"))
        gas = InvoiceLineItemFactory(
            invoice=invoice,
            amount=Decimal("200.00"),
            kind=InvoiceLineItem.Kind.GAS,
        )
        invoice.btc_line_items.set([gas])
        fake_intent = MagicMock(
            id="pi_split", client_secret="secret",
            status="requires_payment_method",
        )
        fake_intent.to_dict.return_value = {
            "status": "requires_payment_method"
        }
        mock_create = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.create",
            return_value=fake_intent,
        )

        create_payment_intent_for_invoice(invoice)

        # $1000 of rent, not the $1200 invoice total.
        assert mock_create.call_args.kwargs["amount"] == 100000

    def test_bills_the_credited_item_net_of_its_btc_credit(self, mocker):
        """Once a shortfall is credited via BTC, the card leg must
        bill the netted remainder, not the item's full amount -- else
        the landlord collects the credited portion twice (#53).
        """
        invoice = _onboarded_invoice(
            status=Invoice.Status.UNDERPAID,
            remainder_owed_usd=Decimal("70.00"),
            btc_credited_txid="short-tx",
            btc_credited_usd=Decimal("30.00"),
        )
        item = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("100.00")
        )
        invoice.btc_line_items.set([item])
        invoice.btc_round_line_items.set([item])
        fake_intent = MagicMock(
            id="pi_netted", client_secret="secret",
            status="requires_payment_method",
        )
        fake_intent.to_dict.return_value = {
            "status": "requires_payment_method"
        }
        mock_create = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.create",
            return_value=fake_intent,
        )

        create_payment_intent_for_invoice(invoice)

        assert mock_create.call_args.kwargs["amount"] == 7000

    def test_bills_the_full_total_when_btc_covers_every_charge(
        self, mocker
    ):
        """Marking every charge as BTC-billed doesn't take the card
        leg off the table -- either rail can still settle the
        invoice on its own.
        """
        invoice = _onboarded_invoice()
        only_item = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("500.00")
        )
        invoice.btc_line_items.set([only_item])
        fake_intent = MagicMock(
            id="pi_full", client_secret="secret",
            status="requires_payment_method",
        )
        fake_intent.to_dict.return_value = {
            "status": "requires_payment_method"
        }
        mock_create = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.create",
            return_value=fake_intent,
        )

        create_payment_intent_for_invoice(invoice)

        assert mock_create.call_args.kwargs["amount"] == 50000

    def test_reuses_existing_intent(self, mocker):
        invoice = _onboarded_invoice(stripe_payment_intent_id="pi_existing")
        # 'processing' is real money in flight, so the reprice branch
        # (which would otherwise call the unmocked .modify) never runs.
        fake_intent = MagicMock(id="pi_existing", status="processing")
        fake_intent.to_dict.return_value = {"status": "processing"}
        mock_retrieve = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            return_value=fake_intent,
        )
        mock_create = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.create"
        )

        result = create_payment_intent_for_invoice(invoice)

        assert result is fake_intent
        mock_retrieve.assert_called_once_with(
            "pi_existing", stripe_account="acct_landlord"
        )
        mock_create.assert_not_called()

    def test_creates_fresh_intent_when_existing_is_canceled(self, mocker):
        invoice = _onboarded_invoice(stripe_payment_intent_id="pi_stale")
        InvoiceLineItemFactory(invoice=invoice, amount=Decimal("50.00"))
        stale_intent = MagicMock(id="pi_stale", status="canceled")
        fresh_intent = MagicMock(
            id="pi_fresh123", client_secret="secret",
            status="requires_payment_method",
        )
        fresh_intent.to_dict.return_value = {
            "status": "requires_payment_method"
        }
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            return_value=stale_intent,
        )
        mock_create = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.create",
            return_value=fresh_intent,
        )

        result = create_payment_intent_for_invoice(invoice)

        assert result is fresh_intent
        mock_create.assert_called_once_with(
            amount=5000,
            currency="usd",
            payment_method_types=["cashapp"],
            metadata={"invoice_id": str(invoice.id)},
            stripe_account="acct_landlord",
            idempotency_key=(
                f"invoice-{invoice.id}-intent-retry-pi_stale"
            ),
        )
        invoice.refresh_from_db()
        assert invoice.stripe_payment_intent_id == "pi_fresh123"

    def test_raises_and_reconciles_when_existing_already_succeeded(
        self, mocker
    ):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_done",
            status=Invoice.Status.SENT,
        )
        succeeded_intent = MagicMock(id="pi_done", status="succeeded")
        succeeded_intent.to_dict.return_value = {
            "metadata": {"invoice_id": str(invoice.id)}
        }
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            return_value=succeeded_intent,
        )
        mock_create = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.create"
        )

        with pytest.raises(InvoiceAlreadyPaidError):
            create_payment_intent_for_invoice(invoice)

        mock_create.assert_not_called()
        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.PAID

    def test_raises_if_landlord_not_onboarded(self, mocker):
        invoice = InvoiceFactory()  # default LandlordFactory: not onboarded
        mock_create = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.create"
        )

        with pytest.raises(LandlordNotOnboardedError):
            create_payment_intent_for_invoice(invoice)

        mock_create.assert_not_called()


class TestCardRoundExpiry:
    def test_reads_the_nested_qr_code_expiry(self):
        now = timezone.now()
        future = now + timedelta(minutes=10)
        payment_intent = {
            "next_action": {
                "cashapp_handle_redirect_or_display_qr_code": {
                    "qr_code": {"expires_at": int(future.timestamp())}
                }
            }
        }

        expiry = _card_round_expiry(payment_intent, now)

        assert abs((expiry - future).total_seconds()) < 1

    def test_falls_back_when_next_action_is_missing(self):
        now = timezone.now()
        assert _card_round_expiry({}, now) == now + CARD_ROUND_WINDOW

    def test_falls_back_when_cashapp_key_is_missing(self):
        now = timezone.now()
        payment_intent = {"next_action": {}}

        expiry = _card_round_expiry(payment_intent, now)

        assert expiry == now + CARD_ROUND_WINDOW

    def test_falls_back_when_qr_code_is_missing(self):
        now = timezone.now()
        payment_intent = {
            "next_action": {
                "cashapp_handle_redirect_or_display_qr_code": {}
            }
        }

        expiry = _card_round_expiry(payment_intent, now)

        assert expiry == now + CARD_ROUND_WINDOW

    def test_falls_back_when_expires_at_is_not_an_int(self):
        now = timezone.now()
        payment_intent = {
            "next_action": {
                "cashapp_handle_redirect_or_display_qr_code": {
                    "qr_code": {"expires_at": "soon"}
                }
            }
        }

        expiry = _card_round_expiry(payment_intent, now)

        assert expiry == now + CARD_ROUND_WINDOW

    def test_falls_back_when_expiry_is_already_past(self):
        """Returning the fallback (not the stale timestamp) gives
        natural backoff -- at most one Stripe call per window.
        """
        now = timezone.now()
        past = now - timedelta(minutes=5)
        payment_intent = {
            "next_action": {
                "cashapp_handle_redirect_or_display_qr_code": {
                    "qr_code": {"expires_at": int(past.timestamp())}
                }
            }
        }

        expiry = _card_round_expiry(payment_intent, now)

        assert expiry == now + CARD_ROUND_WINDOW


class TestRefreshCardPaymentState:
    def test_requires_action_with_qr_expiry_writes_both_fields(
        self, mocker
    ):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_1",
            stripe_intent_status="requires_payment_method",
        )
        future = timezone.now() + timedelta(minutes=12)
        fake_intent = MagicMock(id="pi_1", status="requires_action")
        fake_intent.to_dict.return_value = {
            "status": "requires_action",
            "next_action": {
                "cashapp_handle_redirect_or_display_qr_code": {
                    "qr_code": {"expires_at": int(future.timestamp())}
                }
            },
        }
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            return_value=fake_intent,
        )

        result = refresh_card_payment_state(invoice)

        assert result.stripe_intent_status == "requires_action"
        assert abs(
            (result.stripe_round_expires_at - future).total_seconds()
        ) < 1

    def test_requires_payment_method_nulls_the_expiry(self, mocker):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_1",
            stripe_intent_status="requires_action",
            stripe_round_expires_at=(
                timezone.now() + timedelta(minutes=5)
            ),
        )
        fake_intent = MagicMock(
            id="pi_1", status="requires_payment_method"
        )
        fake_intent.to_dict.return_value = {
            "status": "requires_payment_method"
        }
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            return_value=fake_intent,
        )

        result = refresh_card_payment_state(invoice)

        assert result.stripe_intent_status == "requires_payment_method"
        assert result.stripe_round_expires_at is None

    def test_stripe_error_leaves_the_invoice_untouched(self, mocker):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_1",
            stripe_intent_status="requires_action",
            stripe_round_expires_at=(
                timezone.now() + timedelta(minutes=5)
            ),
        )
        original_expires_at = invoice.stripe_round_expires_at
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            side_effect=stripe.StripeError("boom"),
        )

        result = refresh_card_payment_state(invoice)

        assert result.stripe_intent_status == "requires_action"
        assert result.stripe_round_expires_at == original_expires_at
        invoice.refresh_from_db()
        assert invoice.stripe_intent_status == "requires_action"

    def test_noop_with_no_intent_id(self):
        invoice = _onboarded_invoice(stripe_payment_intent_id="")
        assert refresh_card_payment_state(invoice) is invoice

    def test_noop_for_terminal_status(self, mocker):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_1",
            stripe_intent_status="succeeded",
        )
        mock_retrieve = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve"
        )

        refresh_card_payment_state(invoice)

        mock_retrieve.assert_not_called()


class TestCancelCardPaymentAttempt:
    def test_happy_path_cancels_and_unfreezes(self, mocker):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_1",
            stripe_intent_status="requires_action",
            stripe_round_expires_at=(
                timezone.now() + timedelta(minutes=5)
            ),
        )
        item = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("100.00")
        )
        invoice.stripe_round_line_items.set([item])
        retrieved_intent = MagicMock(
            id="pi_1", status="requires_action"
        )
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            return_value=retrieved_intent,
        )
        canceled_intent = MagicMock(id="pi_1", status="canceled")
        canceled_intent.to_dict.return_value = {"status": "canceled"}
        mock_cancel = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.cancel",
            return_value=canceled_intent,
        )

        result = cancel_card_payment_attempt(invoice)

        mock_cancel.assert_called_once_with(
            "pi_1", stripe_account="acct_landlord"
        )
        assert result.stripe_intent_status == "canceled"
        assert list(result.stripe_round_line_items.all()) == []
        assert item.id not in result.frozen_line_item_ids

    def test_processing_raises_and_never_calls_cancel(self, mocker):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_1",
            stripe_intent_status="processing",
        )
        retrieved_intent = MagicMock(id="pi_1", status="processing")
        retrieved_intent.to_dict.return_value = {"status": "processing"}
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            return_value=retrieved_intent,
        )
        mock_cancel = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.cancel"
        )

        with pytest.raises(CardCancelNotAllowedError):
            cancel_card_payment_attempt(invoice)

        mock_cancel.assert_not_called()

    def test_retrieve_returns_succeeded_settles_inline_and_raises(
        self, mocker
    ):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_1",
            stripe_intent_status="processing",
            status=Invoice.Status.SENT,
        )
        succeeded_intent = MagicMock(id="pi_1", status="succeeded")
        succeeded_intent.to_dict.return_value = {
            "metadata": {"invoice_id": str(invoice.id)}
        }
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            return_value=succeeded_intent,
        )
        mock_cancel = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.cancel"
        )

        with pytest.raises(CardCancelNotAllowedError):
            cancel_card_payment_attempt(invoice)

        mock_cancel.assert_not_called()
        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.PAID

    def test_invalid_request_error_maps_to_cancel_not_allowed(
        self, mocker
    ):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_1",
            stripe_intent_status="requires_action",
        )
        retrieved_intent = MagicMock(
            id="pi_1", status="requires_action"
        )
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            return_value=retrieved_intent,
        )
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.cancel",
            side_effect=stripe.InvalidRequestError("raced", None),
        )

        with pytest.raises(CardCancelNotAllowedError):
            cancel_card_payment_attempt(invoice)

    def test_raises_with_no_intent_id(self):
        invoice = _onboarded_invoice(stripe_payment_intent_id="")

        with pytest.raises(CardCancelNotAllowedError):
            cancel_card_payment_attempt(invoice)


class TestHandlePaymentIntentStateChange:
    def test_canceled_clears_the_round_line_items(self):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_1",
            stripe_intent_status="requires_action",
        )
        item = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("100.00")
        )
        invoice.stripe_round_line_items.set([item])

        handle_payment_intent_state_change(
            {
                "id": "pi_1",
                "status": "canceled",
                "metadata": {"invoice_id": str(invoice.id)},
            },
            connected_account_id="acct_landlord",
        )

        invoice.refresh_from_db()
        assert invoice.stripe_intent_status == "canceled"
        assert list(invoice.stripe_round_line_items.all()) == []

    def test_payment_failed_keeps_the_round_line_items(self):
        """A failed-but-reusable intent is re-priced in place by the
        next /pay/ call -- clearing the snapshot here would let a
        later success settle against a scope re-derived after the
        landlord already re-scoped.
        """
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_1",
            stripe_intent_status="requires_action",
        )
        item = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("100.00")
        )
        invoice.stripe_round_line_items.set([item])

        handle_payment_intent_state_change(
            {
                "id": "pi_1",
                "status": "payment_failed",
                "metadata": {"invoice_id": str(invoice.id)},
            },
            connected_account_id="acct_landlord",
        )

        invoice.refresh_from_db()
        assert invoice.stripe_intent_status == "payment_failed"
        assert {
            i.id for i in invoice.stripe_round_line_items.all()
        } == {item.id}

    def test_wrong_connected_account_is_noop(self):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_1",
            stripe_intent_status="requires_action",
        )

        handle_payment_intent_state_change(
            {
                "id": "pi_1",
                "status": "canceled",
                "metadata": {"invoice_id": str(invoice.id)},
            },
            connected_account_id="acct_someone_else",
        )

        invoice.refresh_from_db()
        assert invoice.stripe_intent_status == "requires_action"

    def test_superseded_intent_id_is_noop(self):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_current",
            stripe_intent_status="requires_action",
        )

        handle_payment_intent_state_change(
            {
                "id": "pi_old",
                "status": "canceled",
                "metadata": {"invoice_id": str(invoice.id)},
            },
            connected_account_id="acct_landlord",
        )

        invoice.refresh_from_db()
        assert invoice.stripe_intent_status == "requires_action"


class TestHandlePaymentIntentSucceeded:
    def test_marks_matching_invoice_paid_when_account_matches(self):
        invoice = _onboarded_invoice(status=Invoice.Status.SENT)

        handle_payment_intent_succeeded(
            {"metadata": {"invoice_id": str(invoice.id)}},
            connected_account_id="acct_landlord",
        )

        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.PAID

    def test_mismatched_connected_account_is_noop(self):
        """A landlord can't mark another landlord's invoice paid by
        forging metadata on a PaymentIntent created on their own
        (Standard, self-owned) connected account.
        """
        invoice = _onboarded_invoice(status=Invoice.Status.SENT)

        handle_payment_intent_succeeded(
            {"metadata": {"invoice_id": str(invoice.id)}},
            connected_account_id="acct_someone_else",
        )

        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.SENT

    def test_missing_metadata_is_noop(self):
        invoice = _onboarded_invoice(status=Invoice.Status.SENT)

        handle_payment_intent_succeeded(
            {}, connected_account_id="acct_landlord"
        )

        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.SENT

    def test_empty_invoice_id_is_noop(self):
        invoice = _onboarded_invoice(status=Invoice.Status.SENT)

        handle_payment_intent_succeeded(
            {"metadata": {"invoice_id": ""}},
            connected_account_id="acct_landlord",
        )

        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.SENT

    def test_nonexistent_invoice_id_is_noop_no_error(self):
        handle_payment_intent_succeeded(
            {"metadata": {"invoice_id": "999999"}},
            connected_account_id="acct_landlord",
        )
        # No exception raised; nothing to assert against.

    def test_consumes_full_btc_credit_when_card_round_covers_it(self):
        """A credited shortfall must be cleared once the card leg
        settles the exact item it was credited against -- otherwise
        the invoice sticks at UNDERPAID forever (#53).
        """
        invoice = _onboarded_invoice(
            status=Invoice.Status.UNDERPAID,
            remainder_owed_usd=Decimal("70.00"),
            btc_credited_txid="short-tx",
            btc_credited_usd=Decimal("30.00"),
        )
        item = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("100.00")
        )
        invoice.btc_line_items.set([item])
        invoice.btc_round_line_items.set([item])

        handle_payment_intent_succeeded(
            {"metadata": {"invoice_id": str(invoice.id)}},
            connected_account_id="acct_landlord",
        )

        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.PAID
        assert invoice.remainder_owed_usd is None
        assert invoice.btc_credited_txid == ""
        assert invoice.btc_credited_usd is None
        settlement = invoice.settlements.get(
            rail=InvoiceSettlement.Rail.CARD
        )
        assert settlement.credited_txid == "short-tx"
        assert settlement.credited_usd == Decimal("30.00")

    def test_consumes_credit_when_intent_status_is_still_processing(
        self,
    ):
        """Regression for #55: the credited item's `btc_round_line_items`
        snapshot may be empty (falling back to `btc_scope_line_items`),
        which excludes an item still `card_round_is_live`. Consumption
        must not depend on `stripe_intent_status` already reading
        "succeeded" -- this event is what makes it so.
        """
        invoice = _onboarded_invoice(
            status=Invoice.Status.UNDERPAID,
            remainder_owed_usd=Decimal("70.00"),
            btc_credited_txid="short-tx",
            btc_credited_usd=Decimal("30.00"),
            stripe_intent_status="processing",
        )
        item = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("100.00")
        )
        invoice.btc_line_items.set([item])
        invoice.stripe_round_line_items.set([item])

        handle_payment_intent_succeeded(
            {"metadata": {"invoice_id": str(invoice.id)}},
            connected_account_id="acct_landlord",
        )

        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.PAID
        assert invoice.remainder_owed_usd is None
        assert invoice.btc_credited_txid == ""
        assert invoice.btc_credited_usd is None

    def test_credit_survives_when_card_round_covers_other_items_only(
        self,
    ):
        invoice = _onboarded_invoice(
            status=Invoice.Status.UNDERPAID,
            remainder_owed_usd=Decimal("20.00"),
            btc_credited_txid="short-tx",
            btc_credited_usd=Decimal("30.00"),
        )
        gas = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("50.00"), kind="gas"
        )
        rent = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("100.00"), kind="rent"
        )
        invoice.btc_line_items.set([gas])
        invoice.btc_round_line_items.set([gas])
        invoice.stripe_round_line_items.set([rent])

        handle_payment_intent_succeeded(
            {"metadata": {"invoice_id": str(invoice.id)}},
            connected_account_id="acct_landlord",
        )

        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.UNDERPAID
        assert invoice.remainder_owed_usd == Decimal("20.00")
        assert invoice.btc_credited_txid == "short-tx"
        assert invoice.btc_credited_usd == Decimal("30.00")


class TestStartConnectOnboarding:
    def test_creates_account_when_missing_and_returns_link_url(self, mocker):
        landlord = LandlordFactory(stripe_account_id="")
        mock_account_create = mocker.patch(
            "payments.stripe_services.stripe.Account.create",
            return_value=MagicMock(id="acct_new123"),
        )
        mock_link_create = mocker.patch(
            "payments.stripe_services.stripe.AccountLink.create",
            return_value=MagicMock(url="https://connect.stripe.com/setup/x"),
        )

        url = start_connect_onboarding(landlord)

        assert url == "https://connect.stripe.com/setup/x"
        mock_account_create.assert_called_once_with(type="standard")
        landlord.refresh_from_db()
        assert landlord.stripe_account_id == "acct_new123"
        mock_link_create.assert_called_once()
        assert (
            mock_link_create.call_args.kwargs["account"] == "acct_new123"
        )

    def test_reuses_existing_account(self, mocker):
        landlord = LandlordFactory(stripe_account_id="acct_existing")
        mock_account_create = mocker.patch(
            "payments.stripe_services.stripe.Account.create"
        )
        mocker.patch(
            "payments.stripe_services.stripe.AccountLink.create",
            return_value=MagicMock(url="https://connect.stripe.com/setup/y"),
        )

        url = start_connect_onboarding(landlord)

        assert url == "https://connect.stripe.com/setup/y"
        mock_account_create.assert_not_called()


class TestHandleAccountUpdated:
    def test_syncs_charges_enabled_true(self):
        landlord = LandlordFactory(
            stripe_account_id="acct_1", stripe_charges_enabled=False
        )

        handle_account_updated({"id": "acct_1", "charges_enabled": True})

        landlord.refresh_from_db()
        assert landlord.stripe_charges_enabled is True

    def test_syncs_charges_enabled_false(self):
        landlord = LandlordFactory(
            stripe_account_id="acct_1", stripe_charges_enabled=True
        )

        handle_account_updated({"id": "acct_1", "charges_enabled": False})

        landlord.refresh_from_db()
        assert landlord.stripe_charges_enabled is False

    def test_unknown_account_id_is_noop(self):
        handle_account_updated(
            {"id": "acct_unknown", "charges_enabled": True}
        )
        # No exception raised; nothing to assert against.


class TestSplitPaymentSettlement:
    """A split invoice reaches PAID only once both legs land."""

    def _split_invoice(self) -> Invoice:
        invoice, gas = _two_line_item_invoice(status=Invoice.Status.SENT)
        return attach_btc_payment(
            invoice, "bc1qexample", line_item_ids=[gas.id]
        )

    def test_btc_leg_alone_leaves_invoice_partial(self, mocker):
        invoice = self._split_invoice()
        mocker.patch(
            "payments.services._fetch_address_txs",
            return_value=[{"txid": "abc", "status": {"confirmed": True}}],
        )
        mocker.patch(
            "payments.services._find_matching_output",
            return_value={"txid": "abc", "status": {"confirmed": True}},
        )
        invoice.btc_watch_expires_at = timezone.now() + timedelta(minutes=5)

        result = check_btc_payment(invoice)

        assert result.status == Invoice.Status.PARTIAL
        assert result.btc_settled_at is not None
        assert result.stripe_settled_at is None

    def test_card_leg_alone_leaves_invoice_partial(self):
        invoice = self._split_invoice()
        landlord = invoice.billing_period.landlord

        handle_payment_intent_succeeded(
            {"metadata": {"invoice_id": str(invoice.id)}},
            connected_account_id=landlord.stripe_account_id,
        )

        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.PARTIAL
        assert invoice.stripe_settled_at is not None

    def test_both_legs_settle_the_invoice(self, mocker):
        invoice = self._split_invoice()
        invoice.btc_watch_expires_at = timezone.now() + timedelta(minutes=5)
        mocker.patch(
            "payments.services._fetch_address_txs",
            return_value=[{"txid": "abc", "status": {"confirmed": True}}],
        )
        mocker.patch(
            "payments.services._find_matching_output",
            return_value={"txid": "abc", "status": {"confirmed": True}},
        )
        invoice = check_btc_payment(invoice)
        assert invoice.status == Invoice.Status.PARTIAL
        landlord = invoice.billing_period.landlord

        handle_payment_intent_succeeded(
            {"metadata": {"invoice_id": str(invoice.id)}},
            connected_account_id=landlord.stripe_account_id,
        )

        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.PAID

    def test_unsplit_invoice_still_settles_on_one_leg(self):
        """The card leg covering the whole invoice means PAID outright,
        which is how every pre-split invoice behaves.
        """
        invoice = _btc_enabled_invoice(status=Invoice.Status.SENT)
        InvoiceLineItemFactory(invoice=invoice)
        landlord = invoice.billing_period.landlord

        handle_payment_intent_succeeded(
            {"metadata": {"invoice_id": str(invoice.id)}},
            connected_account_id=landlord.stripe_account_id,
        )

        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.PAID

    def test_underpaying_a_split_invoice_outranks_partial(self):
        """Both statuses apply when a renter underpays one leg of a
        split invoice, and status holds only one value -- being short
        needs chasing, so it wins over a merely-missing second leg.
        """
        invoice = self._split_invoice()
        invoice.stripe_settled_at = timezone.now()
        invoice.remainder_owed_usd = Decimal("40.00")
        invoice.save(
            update_fields=["stripe_settled_at", "remainder_owed_usd"]
        )

        assert resolve_settled_status(invoice) == Invoice.Status.UNDERPAID

    def test_settling_the_btc_leg_clears_a_prior_shortfall(self, mocker):
        """The tx topping up a shortfall settles the leg, so a stale
        remainder mustn't drag the invoice back to UNDERPAID.
        """
        invoice = self._split_invoice()
        landlord = invoice.billing_period.landlord
        handle_payment_intent_succeeded(
            {"metadata": {"invoice_id": str(invoice.id)}},
            connected_account_id=landlord.stripe_account_id,
        )
        invoice.refresh_from_db()
        invoice.remainder_owed_usd = Decimal("40.00")
        invoice.save(update_fields=["remainder_owed_usd"])
        invoice.btc_watch_expires_at = timezone.now() + timedelta(minutes=5)
        mocker.patch(
            "payments.services._fetch_address_txs",
            return_value=[{"txid": "abc", "status": {"confirmed": True}}],
        )
        mocker.patch(
            "payments.services._find_matching_output",
            return_value={"txid": "abc", "status": {"confirmed": True}},
        )

        result = check_btc_payment(invoice)

        assert result.remainder_owed_usd is None
        assert result.status == Invoice.Status.PAID

    def test_watch_quotes_only_the_btc_portion(self, mocker):
        invoice = self._split_invoice()
        mocker.patch(
            "payments.services.get_btc_usd_price", return_value=50000
        )

        result = initiate_btc_watch(invoice)

        # $200 of gas @ $50k/BTC, not the $1200 invoice total.
        assert result.btc_amount_sats == 400000

    def test_second_round_quotes_remaining_items_after_first_settles(
        self, mocker
    ):
        """The BTC-scoped gas item settling doesn't leave the next quote
        empty -- it correctly rolls forward to whatever's still unpaid,
        which is what makes a second BTC round representable at all.
        """
        invoice = self._split_invoice()
        invoice.btc_watch_expires_at = timezone.now() + timedelta(minutes=5)
        mocker.patch(
            "payments.services._fetch_address_txs",
            return_value=[{"txid": "abc", "status": {"confirmed": True}}],
        )
        mocker.patch(
            "payments.services._find_matching_output",
            return_value={"txid": "abc", "status": {"confirmed": True}},
        )
        invoice = check_btc_payment(invoice)
        assert invoice.status == Invoice.Status.PARTIAL
        assert invoice.btc_txid == ""

        mocker.patch(
            "payments.services.get_btc_usd_price", return_value=50000
        )
        result = initiate_btc_watch(invoice)

        # $1000 of rent remaining, not zero and not the $1200 total.
        assert result.btc_amount_sats == 2000000
        assert result.btc_watch_expires_at is not None


