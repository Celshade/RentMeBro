import { loadStripe, type Stripe } from '@stripe/stripe-js';
import { useEffect, useRef, useState } from 'react';
import { ApiError, apiFetch } from '../api/client';
import { formatClockTime, formatCountdown } from '../api/format';

// Dormant while Stripe is disabled (v0.1): nothing imports this module,
// so it never reaches the production bundle. Re-enable by mounting
// `PayInvoiceCashApp` again in `PayInvoice.tsx` (see `STRIPE_ENABLED`
// in `api/features.ts`).


// How often to poll for the Cash App payment landing while the QR is
// up. Reuses POST /pay/ itself as the status check -- a still-open
// intent just gets re-synced and returns 200, while a settled one is
// reconciled server-side and answers with a 400 (already paid, in one
// of a couple wordings depending on which path resolved it), which is
// this loop's success signal.
const CASH_APP_POLL_INTERVAL_MS = 4_000;

/**
 * The subset of Stripe's Cash App Pay `next_action` payload this app
 * reads. `@stripe/stripe-js`'s `PaymentIntent.NextAction` type doesn't
 * cover this action yet, so the raw payload is narrowed to this shape
 * instead of trusting the SDK's types.
 */
interface CashAppNextAction {
  cashapp_handle_redirect_or_display_qr_code?: {
    hosted_instructions_url: string;
    qr_code: {
      image_url_png: string;
      expires_at: number;
    };
  };
}

const PUBLISHABLE_KEY = import.meta.env.VITE_STRIPE_PUBLISHABLE_KEY as string;

/**
 * `stripePromise` must be initialized with `stripeAccount` matching the
 * landlord's connected account (the PaymentIntent lives there, not on
 * the platform account), so it can't be a module-level constant — a
 * fresh instance is loaded per invoice once we know that account id.
 */
const stripePromiseCache = new Map<string, Promise<Stripe | null>>();


/**
 * Loads (or reuses) a Stripe.js instance scoped to a connected account.
 * @param stripeAccountId - The landlord's connected Stripe account id.
 */
function loadStripeForAccount(stripeAccountId: string) {
  const cached = stripePromiseCache.get(stripeAccountId);
  if (cached) return cached;
  const promise = loadStripe(PUBLISHABLE_KEY, {
    stripeAccount: stripeAccountId,
  });
  stripePromiseCache.set(stripeAccountId, promise);
  return promise;
}


/**
 * @property client_secret - Stripe PaymentIntent client secret.
 * @property stripe_account_id - The landlord's connected Stripe account
 *   the PaymentIntent was created on.
 * @property intent_status - The PaymentIntent's current Stripe status,
 *   used to decide whether a cancel control should be offered before
 *   the QR code exists.
 */
interface PayIntentResponse {
  client_secret: string;
  stripe_account_id: string;
  intent_status: string;
}

// Mirrors payments/services.py's _CANCELABLE_INTENT_STATUSES -- these
// are the statuses cancel_card_payment_attempt will actually act on.
const CANCELABLE_INTENT_STATUSES = new Set([
  'requires_payment_method',
  'requires_confirmation',
  'requires_action',
]);


/**
 * Fetches a Stripe PaymentIntent for an invoice, confirms it as a
 * Cash App Pay charge, and renders the resulting QR code inline
 * instead of handing off to Stripe's hosted overlay -- which used to
 * make the "Never mind — don't pay" button unreachable once the QR
 * was up, since the overlay ate all clicks.
 * @param props.invoiceId - The invoice to pay.
 * @param props.payFull - Bill the full card-payable balance instead
 *   of just the unscoped portion.
 * @param props.onPaid - Called after the renter successfully pays.
 * @param props.onClose - Called once a cancelled payment attempt has
 *   been torn down server-side, so the caller can collapse the panel
 *   instead of it silently reopening on a fresh PaymentIntent.
 */
export function PayInvoiceCashApp({
  invoiceId,
  payFull,
  onPaid,
  onClose,
}: {
  invoiceId: number;
  payFull: boolean;
  onPaid: () => void;
  onClose: () => void;
}) {
  const [payIntent, setPayIntent] = useState<PayIntentResponse | null>(null);
  const [stripe, setStripe] = useState<Stripe | null>(null);
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [qrCode, setQrCode] = useState<{
    imageUrl: string;
    expiresAt: number;
  } | null>(null);
  const [hostedInstructionsUrl, setHostedInstructionsUrl] = useState<
    string | null
  >(null);
  const [now, setNow] = useState(() => new Date());
  const [refreshKey, setRefreshKey] = useState(0);
  const onPaidRef = useRef(onPaid);
  onPaidRef.current = onPaid;

  useEffect(() => {
    setPayIntent(null);
    setStripe(null);
    setQrCode(null);
    setHostedInstructionsUrl(null);
    setError(null);
    setFetchError(null);
    apiFetch<PayIntentResponse>(`/api/invoices/${invoiceId}/pay/`, {
      method: 'POST',
      body: { pay_full: payFull },
    })
      .then((intent) => {
        setPayIntent(intent);
        return loadStripeForAccount(intent.stripe_account_id);
      })
      .then(setStripe)
      .catch((err: Error) => setFetchError(err.message));
  }, [invoiceId, payFull, refreshKey]);

  useEffect(() => {
    if (!qrCode) return;
    const timer = setInterval(() => setNow(new Date()), 1000);
    return () => clearInterval(timer);
  }, [qrCode]);

  useEffect(() => {
    if (!qrCode) return;
    const timer = setInterval(() => {
      apiFetch<PayIntentResponse>(`/api/invoices/${invoiceId}/pay/`, {
        method: 'POST',
        body: { pay_full: payFull },
      }).catch((err: Error) => {
        if (err instanceof ApiError && err.status === 400) {
          onPaidRef.current();
        }
      });
    }, CASH_APP_POLL_INTERVAL_MS);
    return () => clearInterval(timer);
  }, [qrCode, invoiceId, payFull]);

  async function handlePay() {
    if (!stripe || !payIntent) return;
    setSubmitting(true);
    setError(null);
    try {
      const result = await stripe.confirmCashappPayment(
        payIntent.client_secret,
        { payment_method: {}, return_url: window.location.href },
        { handleActions: false }
      );
      if (result.error) {
        setError(result.error.message ?? 'Payment failed.');
        return;
      }
      if (result.paymentIntent.status === 'succeeded') {
        onPaidRef.current();
        return;
      }
      const nextAction = result.paymentIntent
        .next_action as unknown as CashAppNextAction | null;
      const cashapp = nextAction?.cashapp_handle_redirect_or_display_qr_code;
      if (!cashapp) {
        setError('Could not start the Cash App payment.');
        return;
      }
      setQrCode({
        imageUrl: cashapp.qr_code.image_url_png,
        expiresAt: cashapp.qr_code.expires_at,
      });
      setHostedInstructionsUrl(cashapp.hosted_instructions_url);
    } finally {
      setSubmitting(false);
    }
  }

  function handleCancel() {
    setCancelling(true);
    setError(null);
    apiFetch(`/api/invoices/${invoiceId}/pay/cancel/`, { method: 'POST' })
      .then(onClose)
      .catch((err: Error) => setError(err.message))
      .finally(() => setCancelling(false));
  }

  if (fetchError) {
    return (
      <div>
        <p role="alert">{fetchError}</p>
        <button
          type="button"
          onClick={() => setRefreshKey((key) => key + 1)}
        >
          Try again
        </button>
      </div>
    );
  }
  if (!payIntent || !stripe) return <p>Preparing payment...</p>;

  if (qrCode) {
    const msRemaining = qrCode.expiresAt * 1000 - now.getTime();
    return (
      <div className="pay-invoice-cashapp">
        {error && <p role="alert">{error}</p>}
        <img
          className="pay-invoice-cashapp__qr"
          src={qrCode.imageUrl}
          alt="Cash App payment QR code"
        />
        <p>
          Scan with the Cash App on your phone, or{' '}
          <a
            href={hostedInstructionsUrl ?? undefined}
            target="_blank"
            rel="noreferrer"
          >
            open the payment page
          </a>
          .
        </p>
        {msRemaining > 0 && (
          <p className="pay-invoice-cashapp__countdown">
            Expires in {formatCountdown(msRemaining)} (
            {formatClockTime(new Date(qrCode.expiresAt * 1000).toISOString())}
            )
          </p>
        )}
        <p role="status">Waiting for payment...</p>
        <button type="button" onClick={handleCancel} disabled={cancelling}>
          {cancelling ? 'Cancelling...' : 'Cancel payment'}
        </button>
      </div>
    );
  }

  const canCancel = CANCELABLE_INTENT_STATUSES.has(payIntent.intent_status);

  return (
    <div>
      {error && <p role="alert">{error}</p>}
      <div className="pay-invoice__actions">
        <button
          type="button"
          className="button--primary"
          onClick={handlePay}
          disabled={submitting}
        >
          {submitting ? 'Starting...' : 'Pay with Cash App'}
        </button>
        {canCancel && (
          <button type="button" onClick={handleCancel} disabled={cancelling}>
            {cancelling ? 'Cancelling...' : 'Cancel payment'}
          </button>
        )}
      </div>
    </div>
  );
}
