"""Test-only urlconf that re-registers the disabled Stripe routes.

`payments/urls.py` doesn't route to the Stripe views while Stripe is
disabled (v0.1). The dormant-code tests select this urlconf with
`pytest.mark.urls` so they stay covered without wiring Stripe into the
real app.
"""

from django.urls import include, path

from config.urls import urlpatterns as base_urlpatterns
from payments.stripe_views import (
    ConnectOnboardingView,
    ConnectStatusView,
    ConnectWebhookView,
    InvoicePaymentCancelView,
    InvoicePaymentIntentView,
    StripeWebhookView,
)

stripe_urlpatterns = [
    path(
        "invoices/<int:invoice_id>/pay/",
        InvoicePaymentIntentView.as_view(),
        name="invoice-pay",
    ),
    path(
        "invoices/<int:invoice_id>/pay/cancel/",
        InvoicePaymentCancelView.as_view(),
        name="invoice-pay-cancel",
    ),
    path(
        "stripe/webhook/", StripeWebhookView.as_view(), name="stripe-webhook"
    ),
    path(
        "stripe/connect-webhook/",
        ConnectWebhookView.as_view(),
        name="stripe-connect-webhook",
    ),
    path(
        "payments/connect/onboard/",
        ConnectOnboardingView.as_view(),
        name="connect-onboard",
    ),
    path(
        "payments/connect/status/",
        ConnectStatusView.as_view(),
        name="connect-status",
    ),
]

urlpatterns = [*base_urlpatterns, path("api/", include(stripe_urlpatterns))]
