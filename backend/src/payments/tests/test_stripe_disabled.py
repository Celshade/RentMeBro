"""Stripe is disabled (v0.1): nothing in the live app may reach it.

Needs no `stripe` install -- blocking the Stripe modules in
`sys.modules` makes any stray import raise instead.
"""

import sys

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from billing.tests.factories import InvoiceFactory, InvoiceLineItemFactory
from payments.services import refresh_payment_state

pytestmark = pytest.mark.django_db

STRIPE_PATHS = [
    "/api/invoices/1/pay/",
    "/api/invoices/1/pay/cancel/",
    "/api/stripe/webhook/",
    "/api/stripe/connect-webhook/",
    "/api/payments/connect/onboard/",
    "/api/payments/connect/status/",
]


@pytest.fixture
def block_stripe(mocker):
    """Makes importing the Stripe modules raise ImportError."""
    mocker.patch.dict(
        sys.modules,
        {
            "stripe": None,
            "payments.stripe_services": None,
            "payments.stripe_views": None,
        },
    )


class TestStripeRoutesAreUnregistered:
    @pytest.mark.parametrize("path", STRIPE_PATHS)
    def test_stripe_paths_return_404(self, path):
        response = APIClient().post(path)

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "name", ["invoice-pay", "stripe-webhook", "connect-status"]
    )
    def test_stripe_route_names_do_not_resolve(self, name):
        from django.urls import NoReverseMatch

        args = [1] if name == "invoice-pay" else []
        with pytest.raises(NoReverseMatch):
            reverse(name, args=args)


class TestLiveAppNeverTouchesStripe:
    def test_refresh_payment_state_skips_the_card_poll(self, block_stripe):
        invoice = InvoiceFactory(
            stripe_payment_intent_id="pi_1",
            stripe_intent_status="requires_action",
        )

        assert refresh_payment_state(invoice) is invoice

    def test_invoice_retrieve_skips_the_card_poll(
        self, block_stripe, api_client, landlord, invoice
    ):
        invoice.stripe_payment_intent_id = "pi_1"
        invoice.stripe_intent_status = "requires_action"
        invoice.save()
        api_client.force_authenticate(user=landlord)

        response = api_client.get(
            reverse("invoice-detail", args=[invoice.id])
        )

        assert response.status_code == 200

    def test_manual_mark_paid_still_works(
        self, block_stripe, api_client, landlord, invoice
    ):
        line_item = InvoiceLineItemFactory(invoice=invoice)
        api_client.force_authenticate(user=landlord)

        response = api_client.post(
            reverse(
                "invoice-line-item-mark-paid",
                args=[invoice.id, line_item.id],
            ),
            data={"rail": "cash"},
        )

        assert response.status_code == 200
