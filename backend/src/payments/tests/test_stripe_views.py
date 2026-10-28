"""Tests for the dormant Stripe views (`payments.stripe_views`).

Skipped wholesale when the optional `stripe` dependency group isn't
installed. Routes come from the test-only `payments.tests.stripe_urls`.
"""

from unittest.mock import Mock

import pytest
from django.urls import reverse

pytest.importorskip("stripe")

from billing.models import Invoice  # noqa: E402
from payments.stripe_services import (  # noqa: E402
    CardCancelNotAllowedError,
    InvoiceAlreadyPaidError,
    LandlordNotOnboardedError,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.urls("payments.tests.stripe_urls"),
]


class TestInvoicePaymentIntentView:
    def test_requires_authentication(self, api_client, invoice):
        response = api_client.post(
            reverse("invoice-pay", args=[invoice.id])
        )
        assert response.status_code == 401

    def test_renter_gets_client_secret_for_own_invoice(
        self, api_client, mocker, renter, invoice
    ):
        mocker.patch(
            "payments.stripe_views.create_payment_intent_for_invoice",
            return_value=Mock(
                client_secret="secret_123",
                status="requires_payment_method",
            ),
        )
        api_client.force_authenticate(user=renter)

        response = api_client.post(
            reverse("invoice-pay", args=[invoice.id])
        )

        assert response.status_code == 200
        assert response.data["client_secret"] == "secret_123"
        assert response.data["intent_status"] == "requires_payment_method"

    def test_other_user_gets_404_for_someone_elses_invoice(
        self, api_client, invoice
    ):
        from accounts.tests.factories import UserFactory

        other_renter = UserFactory()
        api_client.force_authenticate(user=other_renter)

        response = api_client.post(
            reverse("invoice-pay", args=[invoice.id])
        )

        assert response.status_code == 404

    def test_already_paid_invoice_returns_400(
        self, api_client, renter, invoice
    ):
        invoice.status = Invoice.Status.PAID
        invoice.save()
        api_client.force_authenticate(user=renter)

        response = api_client.post(
            reverse("invoice-pay", args=[invoice.id])
        )

        assert response.status_code == 400

    def test_landlord_not_onboarded_returns_400(
        self, api_client, mocker, renter, invoice
    ):
        mocker.patch(
            "payments.stripe_views.create_payment_intent_for_invoice",
            side_effect=LandlordNotOnboardedError("not onboarded"),
        )
        api_client.force_authenticate(user=renter)

        response = api_client.post(
            reverse("invoice-pay", args=[invoice.id])
        )

        assert response.status_code == 400

    def test_already_succeeded_intent_returns_400(
        self, api_client, mocker, renter, invoice
    ):
        mocker.patch(
            "payments.stripe_views.create_payment_intent_for_invoice",
            side_effect=InvoiceAlreadyPaidError("already paid"),
        )
        api_client.force_authenticate(user=renter)

        response = api_client.post(
            reverse("invoice-pay", args=[invoice.id])
        )

        assert response.status_code == 400


class TestConnectOnboardingView:
    def test_requires_landlord(self, api_client, renter):
        api_client.force_authenticate(user=renter)
        response = api_client.post(reverse("connect-onboard"))
        assert response.status_code == 403

    def test_landlord_gets_onboarding_url(
        self, api_client, mocker, landlord
    ):
        mocker.patch(
            "payments.stripe_views.start_connect_onboarding",
            return_value="https://connect.stripe.com/setup/x",
        )
        api_client.force_authenticate(user=landlord)

        response = api_client.post(reverse("connect-onboard"))

        assert response.status_code == 200
        assert (
            response.data["onboarding_url"]
            == "https://connect.stripe.com/setup/x"
        )


class TestConnectStatusView:
    def test_requires_landlord(self, api_client, renter):
        api_client.force_authenticate(user=renter)
        response = api_client.get(reverse("connect-status"))
        assert response.status_code == 403

    def test_reports_connection_status(self, api_client, landlord):
        landlord.stripe_account_id = "acct_1"
        landlord.stripe_charges_enabled = True
        landlord.save()
        api_client.force_authenticate(user=landlord)

        response = api_client.get(reverse("connect-status"))

        assert response.status_code == 200
        assert response.data == {"connected": True, "charges_enabled": True}

    def test_refresh_pulls_live_status_from_stripe(
        self, api_client, mocker, landlord
    ):
        landlord.stripe_account_id = "acct_1"
        landlord.stripe_charges_enabled = False
        landlord.save()
        mocker.patch(
            "payments.stripe_services.stripe.Account.retrieve",
            return_value={"id": "acct_1", "charges_enabled": True},
        )
        api_client.force_authenticate(user=landlord)

        response = api_client.get(
            reverse("connect-status"), {"refresh": "true"}
        )

        assert response.status_code == 200
        assert response.data == {"connected": True, "charges_enabled": True}
        landlord.refresh_from_db()
        assert landlord.stripe_charges_enabled is True

    def test_refresh_is_a_noop_before_onboarding_started(
        self, api_client, mocker, landlord
    ):
        retrieve = mocker.patch("payments.stripe_services.stripe.Account.retrieve")
        api_client.force_authenticate(user=landlord)

        response = api_client.get(
            reverse("connect-status"), {"refresh": "true"}
        )

        assert response.status_code == 200
        assert response.data == {"connected": False, "charges_enabled": False}
        retrieve.assert_not_called()


class TestStripeWebhookView:
    def test_valid_signature_succeeded_event_marks_invoice_paid(
        self, api_client, mocker, landlord, invoice
    ):
        landlord.stripe_account_id = "acct_1"
        landlord.save()
        fake_event = {
            "type": "payment_intent.succeeded",
            "account": "acct_1",
            "data": {"object": {"metadata": {"invoice_id": str(invoice.id)}}},
        }
        mocker.patch(
            "payments.stripe_views.stripe.Webhook.construct_event",
            return_value=fake_event,
        )

        response = api_client.post(
            reverse("stripe-webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="fake-sig",
        )

        assert response.status_code == 200
        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.PAID

    def test_invalid_signature_returns_400(self, api_client, mocker):
        import stripe

        mocker.patch(
            "payments.stripe_views.stripe.Webhook.construct_event",
            side_effect=stripe.SignatureVerificationError("bad sig", "hdr"),
        )

        response = api_client.post(
            reverse("stripe-webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="bad-sig",
        )

        assert response.status_code == 400

    def test_malformed_payload_returns_400(self, api_client, mocker):
        mocker.patch(
            "payments.stripe_views.stripe.Webhook.construct_event",
            side_effect=ValueError("bad payload"),
        )

        response = api_client.post(
            reverse("stripe-webhook"),
            data=b"not json",
            content_type="application/json",
        )

        assert response.status_code == 400

    def test_other_event_types_return_200_and_do_not_update_invoice(
        self, api_client, mocker, invoice
    ):
        fake_event = {
            "type": "payment_intent.created",
            "data": {"object": {"metadata": {"invoice_id": str(invoice.id)}}},
        }
        mocker.patch(
            "payments.stripe_views.stripe.Webhook.construct_event",
            return_value=fake_event,
        )

        response = api_client.post(
            reverse("stripe-webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="fake-sig",
        )

        assert response.status_code == 200
        invoice.refresh_from_db()
        assert invoice.status != Invoice.Status.PAID

    def test_requires_action_event_syncs_intent_state(
        self, api_client, mocker, landlord, invoice
    ):
        landlord.stripe_account_id = "acct_1"
        landlord.save()
        invoice.stripe_payment_intent_id = "pi_1"
        invoice.save()
        fake_event = {
            "type": "payment_intent.requires_action",
            "account": "acct_1",
            "data": {
                "object": {
                    "id": "pi_1",
                    "status": "requires_action",
                    "metadata": {"invoice_id": str(invoice.id)},
                }
            },
        }
        mocker.patch(
            "payments.stripe_views.stripe.Webhook.construct_event",
            return_value=fake_event,
        )

        response = api_client.post(
            reverse("stripe-webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="fake-sig",
        )

        assert response.status_code == 200
        invoice.refresh_from_db()
        assert invoice.stripe_intent_status == "requires_action"

    def test_no_authentication_required(self, api_client, mocker):
        mocker.patch(
            "payments.stripe_views.stripe.Webhook.construct_event",
            return_value={"type": "unrelated.event", "data": {"object": {}}},
        )
        response = api_client.post(
            reverse("stripe-webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="fake-sig",
        )
        assert response.status_code == 200


class TestConnectWebhookView:
    def test_valid_signature_succeeded_event_marks_invoice_paid(
        self, api_client, mocker, landlord, invoice
    ):
        landlord.stripe_account_id = "acct_1"
        landlord.save()
        fake_event = {
            "type": "payment_intent.succeeded",
            "account": "acct_1",
            "data": {"object": {"metadata": {"invoice_id": str(invoice.id)}}},
        }
        mocker.patch(
            "payments.stripe_views.stripe.Webhook.construct_event",
            return_value=fake_event,
        )

        response = api_client.post(
            reverse("stripe-connect-webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="fake-sig",
        )

        assert response.status_code == 200
        invoice.refresh_from_db()
        assert invoice.status == Invoice.Status.PAID

    def test_succeeded_event_from_wrong_account_is_noop(
        self, api_client, mocker, landlord, invoice
    ):
        landlord.stripe_account_id = "acct_1"
        landlord.save()
        fake_event = {
            "type": "payment_intent.succeeded",
            "account": "acct_someone_else",
            "data": {"object": {"metadata": {"invoice_id": str(invoice.id)}}},
        }
        mocker.patch(
            "payments.stripe_views.stripe.Webhook.construct_event",
            return_value=fake_event,
        )

        response = api_client.post(
            reverse("stripe-connect-webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="fake-sig",
        )

        assert response.status_code == 200
        invoice.refresh_from_db()
        assert invoice.status != Invoice.Status.PAID

    def test_canceled_event_syncs_and_clears_round_line_items(
        self, api_client, mocker, landlord, invoice
    ):
        from billing.tests.factories import InvoiceLineItemFactory

        landlord.stripe_account_id = "acct_1"
        landlord.save()
        invoice.stripe_payment_intent_id = "pi_1"
        invoice.stripe_intent_status = "requires_action"
        invoice.save()
        item = InvoiceLineItemFactory(invoice=invoice)
        invoice.stripe_round_line_items.set([item])
        fake_event = {
            "type": "payment_intent.canceled",
            "account": "acct_1",
            "data": {
                "object": {
                    "id": "pi_1",
                    "status": "canceled",
                    "metadata": {"invoice_id": str(invoice.id)},
                }
            },
        }
        mocker.patch(
            "payments.stripe_views.stripe.Webhook.construct_event",
            return_value=fake_event,
        )

        response = api_client.post(
            reverse("stripe-connect-webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="fake-sig",
        )

        assert response.status_code == 200
        invoice.refresh_from_db()
        assert invoice.stripe_intent_status == "canceled"
        assert invoice.stripe_round_line_items.exists() is False

    def test_account_updated_event_syncs_charges_enabled(
        self, api_client, mocker, landlord
    ):
        landlord.stripe_account_id = "acct_1"
        landlord.save()
        fake_event = {
            "type": "account.updated",
            "data": {"object": {"id": "acct_1", "charges_enabled": True}},
        }
        mocker.patch(
            "payments.stripe_views.stripe.Webhook.construct_event",
            return_value=fake_event,
        )

        response = api_client.post(
            reverse("stripe-connect-webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="fake-sig",
        )

        assert response.status_code == 200
        landlord.refresh_from_db()
        assert landlord.stripe_charges_enabled is True

    def test_invalid_signature_returns_400(self, api_client, mocker):
        import stripe

        mocker.patch(
            "payments.stripe_views.stripe.Webhook.construct_event",
            side_effect=stripe.SignatureVerificationError("bad sig", "hdr"),
        )

        response = api_client.post(
            reverse("stripe-connect-webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="bad-sig",
        )

        assert response.status_code == 400


class TestInvoicePaymentCancelView:
    def test_requires_authentication(self, api_client, invoice):
        response = api_client.post(
            reverse("invoice-pay-cancel", args=[invoice.id])
        )
        assert response.status_code == 401

    def test_other_user_gets_404(self, api_client, invoice):
        from accounts.tests.factories import UserFactory

        other_renter = UserFactory()
        api_client.force_authenticate(user=other_renter)
        response = api_client.post(
            reverse("invoice-pay-cancel", args=[invoice.id])
        )
        assert response.status_code == 404

    def test_landlord_gets_404(self, api_client, landlord, invoice):
        """No landlord route exists for this -- a landlord must never
        interfere with a pending renter payment.
        """
        api_client.force_authenticate(user=landlord)
        response = api_client.post(
            reverse("invoice-pay-cancel", args=[invoice.id])
        )
        assert response.status_code == 404

    def test_cancels_for_own_invoice(
        self, api_client, mocker, renter, invoice
    ):
        mocker.patch(
            "payments.stripe_views.cancel_card_payment_attempt",
            return_value=invoice,
        )
        api_client.force_authenticate(user=renter)

        response = api_client.post(
            reverse("invoice-pay-cancel", args=[invoice.id])
        )

        assert response.status_code == 200

    def test_not_allowed_returns_409(
        self, api_client, mocker, renter, invoice
    ):
        mocker.patch(
            "payments.stripe_views.cancel_card_payment_attempt",
            side_effect=CardCancelNotAllowedError("nope"),
        )
        api_client.force_authenticate(user=renter)

        response = api_client.post(
            reverse("invoice-pay-cancel", args=[invoice.id])
        )

        assert response.status_code == 409


