/**
 * Whether the Stripe (Cash App Pay) payment rail is live. Stripe is
 * disabled for v0.1: when false the UI greys out every Stripe control
 * (labelled "Unavailable") and makes no Stripe requests. Must match the
 * backend, where the Stripe routes are unregistered -- see
 * `backend/src/payments/urls.py`.
 */
export const STRIPE_ENABLED = false;
