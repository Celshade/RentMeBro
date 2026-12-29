"""Multi-round tests that exercise the dormant Stripe card rail.

Skipped wholesale when the optional `stripe` dependency group isn't
installed.
"""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from django.utils import timezone

pytest.importorskip("stripe")

from billing.models import Invoice, InvoiceLineItem  # noqa: E402
from billing.tests.factories import InvoiceLineItemFactory  # noqa: E402
from payments.models import InvoiceSettlement  # noqa: E402
from payments.services import (  # noqa: E402
    attach_btc_payment,
    set_line_item_payment_lock,
)
from payments.stripe_services import (  # noqa: E402
    NothingLeftToChargeError,
    create_payment_intent_for_invoice,
    handle_payment_intent_succeeded,
)
from payments.tests.test_services import (  # noqa: E402
    _onboarded_invoice,
    _two_line_item_invoice,
)

pytestmark = pytest.mark.django_db


class TestEveryItemBtcLocked:
    def test_every_item_btc_locked_leaves_nothing_to_charge(self, mocker):
        invoice = _onboarded_invoice()
        invoice.billing_period.landlord.btc_payments_enabled = True
        invoice.billing_period.landlord.save(
            update_fields=["btc_payments_enabled"]
        )
        item = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("500.00")
        )
        invoice = attach_btc_payment(invoice, "bc1qexample")
        invoice = set_line_item_payment_lock(invoice, item.id, "btc")

        with pytest.raises(NothingLeftToChargeError):
            create_payment_intent_for_invoice(invoice)


class TestFullyBtcAssignedStillBillsFullCard:
    def test_every_item_assigned_still_bills_full_card(self, mocker):
        invoice = _onboarded_invoice()
        invoice.billing_period.landlord.btc_payments_enabled = True
        invoice.billing_period.landlord.save(
            update_fields=["btc_payments_enabled"]
        )
        only_item = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("500.00")
        )
        invoice = attach_btc_payment(
            invoice, "bc1qexample", line_item_ids=[only_item.id]
        )

        assert invoice.stripe_portion_usd == invoice.total

        fake_intent = MagicMock(
            id="pi_full", client_secret="secret",
            status="requires_payment_method",
        )
        fake_intent.to_dict.return_value = {
            "status": "requires_payment_method"
        }
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.create",
            return_value=fake_intent,
        )
        result = create_payment_intent_for_invoice(invoice)
        assert result is fake_intent


class TestPayFull:
    def test_pay_full_bills_and_snapshots_card_full_owed(self, mocker):
        invoice, gas = _two_line_item_invoice(status=Invoice.Status.SENT)
        invoice.billing_period.landlord.stripe_account_id = "acct_landlord"
        invoice.billing_period.landlord.stripe_charges_enabled = True
        invoice.billing_period.landlord.save(
            update_fields=["stripe_account_id", "stripe_charges_enabled"]
        )
        invoice = attach_btc_payment(
            invoice, "bc1qexample", line_item_ids=[gas.id]
        )
        fake_intent = MagicMock(
            id="pi_full_pay", client_secret="secret",
            status="requires_payment_method",
        )
        fake_intent.to_dict.return_value = {
            "status": "requires_payment_method"
        }
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.create",
            return_value=fake_intent,
        )

        create_payment_intent_for_invoice(invoice, pay_full=True)

        invoice.refresh_from_db()
        assert {
            item.id for item in invoice.stripe_round_line_items.all()
        } == {item.id for item in invoice.line_items.all()}

        landlord = invoice.billing_period.landlord
        handle_payment_intent_succeeded(
            {
                "id": "pi_full_pay",
                "metadata": {"invoice_id": str(invoice.id)},
            },
            connected_account_id=landlord.stripe_account_id,
        )
        settlement = invoice.settlements.get(rail=InvoiceSettlement.Rail.CARD)
        assert settlement.amount_usd == Decimal("1200.00")
        assert {item.id for item in settlement.line_items.all()} == {
            item.id for item in invoice.line_items.all()
        }


class TestCardSnapshotAndWebhookIdempotency:
    def test_redelivered_webhook_does_not_double_settle(self):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_redeliver"
        )
        InvoiceLineItemFactory(invoice=invoice, amount=Decimal("50.00"))
        landlord = invoice.billing_period.landlord
        payload = {
            "id": "pi_redeliver",
            "metadata": {"invoice_id": str(invoice.id)},
        }

        handle_payment_intent_succeeded(
            payload, connected_account_id=landlord.stripe_account_id
        )
        handle_payment_intent_succeeded(
            payload, connected_account_id=landlord.stripe_account_id
        )

        assert invoice.settlements.count() == 1


class TestCreatePaymentIntentReprice:
    def test_reprices_a_stale_reusable_intent(self, mocker):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_stale_amount"
        )
        InvoiceLineItemFactory(invoice=invoice, amount=Decimal("200.00"))
        stale_intent = MagicMock(
            id="pi_stale_amount", amount=10000,
            status="requires_payment_method",
        )
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            return_value=stale_intent,
        )
        modified_intent = MagicMock(
            id="pi_stale_amount", status="requires_payment_method",
        )
        modified_intent.to_dict.return_value = {
            "status": "requires_payment_method"
        }
        mock_modify = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.modify",
            return_value=modified_intent,
        )

        create_payment_intent_for_invoice(invoice)

        mock_modify.assert_called_once_with(
            "pi_stale_amount",
            amount=20000,
            stripe_account="acct_landlord",
        )

    def test_leaves_a_processing_intent_alone(self, mocker):
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_in_flight"
        )
        InvoiceLineItemFactory(invoice=invoice, amount=Decimal("200.00"))
        processing_intent = MagicMock(
            id="pi_in_flight", amount=10000, status="processing",
        )
        processing_intent.to_dict.return_value = {"status": "processing"}
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            return_value=processing_intent,
        )
        mock_modify = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.modify"
        )

        result = create_payment_intent_for_invoice(invoice)

        mock_modify.assert_not_called()
        assert result is processing_intent

    def test_resnapshots_the_scope_even_when_the_amount_is_unchanged(
        self, mocker
    ):
        """A landlord re-scope that leaves the total the same (locking
        one item to BTC while a same-priced item takes its place) must
        not leave stripe_round_line_items pointing at the old item.
        """
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_same_amount"
        )
        old_item = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("200.00")
        )
        invoice.stripe_round_line_items.set([old_item])
        new_item = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("200.00")
        )
        old_item.payment_lock = InvoiceLineItem.Lock.BTC
        old_item.save(update_fields=["payment_lock"])

        stale_intent = MagicMock(
            id="pi_same_amount", amount=20000,
            status="requires_payment_method",
        )
        stale_intent.to_dict.return_value = {
            "status": "requires_payment_method"
        }
        mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.retrieve",
            return_value=stale_intent,
        )
        mock_modify = mocker.patch(
            "payments.stripe_services.stripe.PaymentIntent.modify"
        )

        create_payment_intent_for_invoice(invoice)

        mock_modify.assert_not_called()  # amount really is unchanged
        assert {
            item.id for item in invoice.stripe_round_line_items.all()
        } == {new_item.id}


class TestExpiryAloneDoesNotClearTheSnapshot:
    def test_a_late_succeeded_settles_the_original_snapshot(self):
        """A card round's local expiry lapsing must not by itself
        clear stripe_round_line_items -- only a Stripe-confirmed
        terminal event may. A `succeeded` webhook that lands after the
        landlord re-scoped must still settle what was actually quoted,
        not a scope re-derived from the invoice's current state.
        """
        invoice = _onboarded_invoice(
            stripe_payment_intent_id="pi_late",
            stripe_intent_status="requires_action",
            stripe_round_expires_at=(
                timezone.now() - timedelta(minutes=1)
            ),
        )
        original_item = InvoiceLineItemFactory(
            invoice=invoice, amount=Decimal("100.00")
        )
        invoice.stripe_round_line_items.set([original_item])

        # The round is no longer live locally, so this mutation is
        # allowed to proceed -- and it changes what a *fresh* quote
        # would cover.
        assert original_item.id not in invoice.frozen_line_item_ids
        InvoiceLineItemFactory(invoice=invoice, amount=Decimal("50.00"))

        handle_payment_intent_succeeded(
            {
                "id": "pi_late",
                "metadata": {"invoice_id": str(invoice.id)},
            },
            connected_account_id="acct_landlord",
        )

        settlement = invoice.settlements.get(
            rail=InvoiceSettlement.Rail.CARD
        )
        assert {
            item.id for item in settlement.line_items.all()
        } == {original_item.id}


